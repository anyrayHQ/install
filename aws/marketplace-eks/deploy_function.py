"""Custom resource that works inside an EKS cluster: writes the Secrets and, for a new cluster, installs the chart."""
import base64
import contextlib
import hashlib
import io
import json
import os
import ssl
import subprocess
import tarfile
import time
import traceback
import urllib.error
import urllib.request

import boto3

HELM_URL = 'https://get.helm.sh/helm-v3.22.2-linux-amd64.tar.gz'
HELM_SHA256 = 'ceb5ab7ba9f8e973a79c23fe68b5932dbf4f943cb2de0679aaf54e68794a9ffd'
WORK = '/tmp'
NAMESPACE = 'anyray'
OWNER = 'anyray.ai/stack'
ADMIN_POLICY = 'cluster-access-policy/AmazonEKSClusterAdminPolicy'
NS_PATH = '/api/v1/namespaces/' + NAMESPACE
BINDINGS = '/apis/eks.amazonaws.com/v1/namespaces/%s/targetgroupbindings' % NAMESPACE
APPLY = '?fieldManager=anyray-stack&force=true'


class Failed(Exception):
    pass


def send(event, context, status, data=None, reason=''):
    body = json.dumps({
        'Status': status,
        'Reason': (reason or 'See CloudWatch log stream ' + context.log_stream_name)[:1000],
        'PhysicalResourceId': event.get('PhysicalResourceId') or event['LogicalResourceId'],
        'StackId': event['StackId'], 'RequestId': event['RequestId'],
        'LogicalResourceId': event['LogicalResourceId'], 'Data': data or {},
    }).encode()
    request = urllib.request.Request(event['ResponseURL'], data=body, method='PUT',
                                     headers={'content-type': '', 'content-length': str(len(body))})
    urllib.request.urlopen(request, timeout=20)


def fetch_helm():
    target = os.path.join(WORK, 'helm')
    if os.path.exists(target):
        return target
    with urllib.request.urlopen(HELM_URL, timeout=60) as response:
        archive = response.read()
    if hashlib.sha256(archive).hexdigest() != HELM_SHA256:
        raise Failed('the helm download from get.helm.sh has the wrong checksum')
    with tarfile.open(fileobj=io.BytesIO(archive), mode='r:gz') as tar:
        binary = tar.extractfile('linux-amd64/helm').read()
    with open(target, 'wb') as f:
        f.write(binary)
    os.chmod(target, 0o755)
    return target


def eks_token(cluster, region):
    sts = boto3.client('sts', region_name=region, endpoint_url='https://sts.%s.amazonaws.com' % region)

    def add_cluster_header(request, **kwargs):
        request.headers['x-k8s-aws-id'] = cluster

    sts.meta.events.register('before-sign.sts.GetCallerIdentity', add_cluster_header)
    url = sts.generate_presigned_url('get_caller_identity', Params={}, ExpiresIn=60, HttpMethod='GET')
    return 'k8s-aws-v1.' + base64.urlsafe_b64encode(url.encode()).decode().rstrip('=')


class Kube:
    def __init__(self, endpoint, ca, token):
        self.endpoint, self.token = endpoint, token
        self.tls = ssl.create_default_context(cadata=base64.b64decode(ca).decode())

    def request(self, method, path, body=None, content_type='application/json'):
        request = urllib.request.Request(
            self.endpoint + path, method=method, data=None if body is None else json.dumps(body).encode(),
            headers={'Authorization': 'Bearer ' + self.token, 'Content-Type': content_type,
                     'Accept': 'application/json'})
        try:
            with urllib.request.urlopen(request, context=self.tls, timeout=20) as response:
                return response.status, json.loads(response.read() or b'{}')
        except urllib.error.HTTPError as error:
            return error.code, {'message': error.read().decode(errors='replace')[:300]}


def expect(answer, what, allowed=(200, 201)):
    status, body = answer
    if status not in allowed:
        raise Failed('Kubernetes refused to %s (%s): %s' % (what, status, body.get('message', '')[:200]))
    return body


@contextlib.contextmanager
def cluster_access(props):
    """In the buyer's own cluster the function is admin only while it works."""
    if props.get('TemporaryAccess') != 'true':
        yield
        return
    eks = boto3.client('eks')
    who = {'clusterName': props['ClusterName'], 'principalArn': props['RoleArn']}
    try:
        eks.create_access_entry(**who)
    except eks.exceptions.ResourceInUseException:
        pass
    try:
        partition = props['RoleArn'].split(':')[1]
        eks.associate_access_policy(policyArn='arn:%s:eks::aws:%s' % (partition, ADMIN_POLICY),
                                    accessScope={'type': 'cluster'}, **who)
        yield
    finally:
        eks.delete_access_entry(**who)


def connect(props):
    cluster = boto3.client('eks').describe_cluster(name=props['ClusterName'])['cluster']
    token = eks_token(props['ClusterName'], props['Region'])
    ca = cluster['certificateAuthority']['data']
    kube = Kube(cluster['endpoint'], ca, token)
    # A new access entry takes a while to be honoured.
    for _ in range(18):
        status, _body = kube.request('GET', NS_PATH)
        if status not in (401, 403):
            break
        time.sleep(5)
    else:
        raise Failed('the cluster still refuses this stack after 90 seconds: check its access entries')
    return kube, {'server': cluster['endpoint'], 'certificate-authority-data': ca}, token


def read_secrets(props):
    sm = boto3.client('secretsmanager')

    def value(prop):
        return sm.get_secret_value(SecretId=props[prop])['SecretString']

    app = {
        'ANYRAY_ADMIN_TOKEN': value('AdminTokenArn'),
        'ANYRAY_OPTIMIZER_TOKEN': value('OptimizerTokenArn'),
        'ANYRAY_CONTENT_KEY': value('ContentKeyArn'),
        'ANYRAY_PSEUDONYM_SALT': value('SaltArn'),
        'ANYRAY_DEPLOYMENT_TOKEN': value('DeploymentTokenArn'),
    }
    database = {'DATABASE_URL': value('DbUrlArn')}
    hidden = list(app.values()) + list(database.values())
    app['ANYRAY_CONTENT_MODE'] = props['ContentMode']
    if props['EnableBedrock'] == 'true':
        # Only says Bedrock is configured; requests are signed with the service account role.
        app['ANYRAY_PROVIDER_KEY_BEDROCK'] = 'task-role'
    return {'anyray-secrets': app, 'anyray-database': database}, hidden


def write_secrets(kube, props, secrets):
    owner = hashlib.sha256(props['StackId'].encode()).hexdigest()[:32]
    if kube.request('GET', NS_PATH)[0] == 404:
        expect(kube.request('POST', '/api/v1/namespaces',
                            {'apiVersion': 'v1', 'kind': 'Namespace', 'metadata': {'name': NAMESPACE}}),
               'create the namespace', allowed=(200, 201, 409))
    # All are checked before any is written, so a refusal leaves the cluster as it was.
    for name in secrets:
        status, found = kube.request('GET', '%s/secrets/%s' % (NS_PATH, name))
        if status == 200 and found.get('metadata', {}).get('labels', {}).get(OWNER) != owner:
            raise Failed('a Secret named %s already exists in namespace %s and this stack did not create it: '
                         'delete or rename it first' % (name, NAMESPACE))
        if status not in (200, 404):
            raise Failed('Kubernetes refused to read Secret %s (%s)' % (name, status))
    for name, data in secrets.items():
        body = {'apiVersion': 'v1', 'kind': 'Secret', 'type': 'Opaque', 'stringData': data,
                'metadata': {'name': name, 'namespace': NAMESPACE, 'labels': {OWNER: owner}}}
        expect(kube.request('PATCH', '%s/secrets/%s%s' % (NS_PATH, name, APPLY), body,
                            'application/apply-patch+yaml'), 'write Secret ' + name)


def helm_environment(cluster, token):
    path = os.path.join(WORK, 'kubeconfig')
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as f:
        json.dump({'apiVersion': 'v1', 'kind': 'Config', 'current-context': 'stack',
                   'clusters': [{'name': 'stack', 'cluster': cluster}],
                   'users': [{'name': 'stack', 'user': {'token': token}}],
                   'contexts': [{'name': 'stack', 'context': {'cluster': 'stack', 'user': 'stack'}}]}, f)
    return dict(os.environ, KUBECONFIG=path, HOME=WORK, HELM_CACHE_HOME=WORK + '/cache',
                HELM_CONFIG_HOME=WORK + '/config', HELM_DATA_HOME=WORK + '/data')


def helm(environment, args, timeout, stdin=None):
    try:
        done = subprocess.run([fetch_helm()] + args, env=environment, input=stdin, capture_output=True, text=True,
                              timeout=timeout)
    except subprocess.TimeoutExpired:
        return 'helm did not answer within %d seconds' % timeout
    return None if done.returncode == 0 else (done.stderr.strip().splitlines() or ['no error text'])[-1][:300]


def registry_login(environment, host):
    token = boto3.client('ecr', region_name=host.split('.')[3]).get_authorization_token()
    password = base64.b64decode(token['authorizationData'][0]['authorizationToken']).decode().split(':', 1)[1]
    error = helm(environment, ['registry', 'login', '--username', 'AWS', '--password-stdin', host], 60, password)
    if error:
        raise Failed('could not sign in to %s: %s' % (host, error))


def why_not_ready(kube):
    """What a person needs to see when the pods did not come up."""
    notes, lease = [], False
    for pod in kube.request('GET', NS_PATH + '/pods')[1].get('items', []):
        name, status = pod['metadata']['name'], pod.get('status', {})
        for condition in status.get('conditions', []):
            if condition.get('type') == 'PodScheduled' and condition.get('status') == 'False':
                notes.append('%s not scheduled: %s' % (name, condition.get('message', '')[:120]))
        for container in status.get('containerStatuses', []):
            if container.get('ready'):
                continue
            state = container.get('state', {})
            detail = state.get('waiting') or state.get('terminated')
            if detail:
                notes.append('%s %s %s' % (name, detail.get('reason', ''), detail.get('message', '')[:120]))
            elif 'running' in state:
                notes.append('%s running but not ready' % name)
                lease = lease or container.get('name') == 'gateway'
    events = kube.request('GET', NS_PATH + '/events?fieldSelector=type%3DWarning')[1].get('items', [])
    notes += list(dict.fromkeys('%s: %s' % (e.get('reason', ''), e.get('message', '')[:120]) for e in events))[-3:]
    if lease:
        notes.insert(0, 'The gateway is not ready until it has its entitlement lease: check the AWS Marketplace '
                        'subscription and outbound HTTPS.')
    return '; '.join(notes)


def install(props, context, kube, cluster, token):
    environment = helm_environment(cluster, token)
    chart = props['ChartRef']
    registry_login(environment, chart[len('oci://'):].split('/')[0])
    values = os.path.join(WORK, 'values.json')
    with open(values, 'w') as f:
        f.write(props['Values'])
    # What is left of the function's time, less what reporting a failure needs.
    seconds = max(60, min(600, context.get_remaining_time_in_millis() // 1000 - 180))
    error = helm(environment, ['upgrade', '--install', 'anyray', chart, '--version', props['ChartVersion'],
                               '--namespace', NAMESPACE, '--values', values, '--wait', '--timeout', '%ds' % seconds],
                 seconds + 30)
    if error:
        raise Failed('helm install failed: %s. %s' % (error, why_not_ready(kube)))


def bind_load_balancer(kube, props):
    for name, service, port, group in (('anyray-gateway', 'gateway', 8787, 'GatewayTargetGroupArn'),
                                       ('anyray-console', 'anyray-proxy', 3000, 'ConsoleTargetGroupArn')):
        body = {'apiVersion': 'eks.amazonaws.com/v1', 'kind': 'TargetGroupBinding',
                'metadata': {'name': name, 'namespace': NAMESPACE},
                'spec': {'serviceRef': {'name': service, 'port': port}, 'targetType': 'ip',
                         'targetGroupARN': props[group]}}
        expect(kube.request('PATCH', '%s/%s%s' % (BINDINGS, name, APPLY), body, 'application/apply-patch+yaml'),
               'attach %s to the load balancer' % service)


def deploy(props, context, hidden):
    with cluster_access(props):
        kube, cluster, token = connect(props)
        hidden.append(token)
        secrets, values = read_secrets(props)
        hidden.extend(values)
        write_secrets(kube, props, secrets)
        if props['Install'] == 'true':
            install(props, context, kube, cluster, token)
            bind_load_balancer(kube, props)


def remove(props):
    """Never fails: a stack that cannot reach its cluster must still be deletable."""
    try:
        if props['Install'] != 'true':
            # Only an access entry a killed run left behind. The buyer's cluster keeps the release and its Secrets.
            if props.get('TemporaryAccess') == 'true':
                boto3.client('eks').delete_access_entry(clusterName=props['ClusterName'],
                                                        principalArn=props['RoleArn'])
            return
        kube, cluster, token = connect(props)
        # Bindings go first; uninstall then removes any load balancer or volume the release asked for itself.
        for name in ('anyray-gateway', 'anyray-console'):
            kube.request('DELETE', '%s/%s' % (BINDINGS, name))
        error = helm(helm_environment(cluster, token),
                     ['uninstall', 'anyray', '--namespace', NAMESPACE, '--ignore-not-found', '--wait',
                      '--timeout', '300s'], 330)
        if error:
            print('uninstall failed:', error)
    except Exception as error:
        print('cleanup skipped:', type(error).__name__)


def handler(event, context):
    props = dict(event['ResourceProperties'], StackId=event['StackId'])
    hidden = []

    def redact(text):
        for value in sorted((v for v in hidden if v), key=len, reverse=True):
            text = text.replace(value, '***')
        return text

    try:
        if event['RequestType'] == 'Delete':
            remove(props)
        else:
            deploy(props, context, hidden)
    except Failed as failure:
        print(redact(str(failure)))
        send(event, context, 'FAILED', reason=redact(str(failure)))
    except Exception as error:
        print(redact(traceback.format_exc()))
        send(event, context, 'FAILED', reason=redact('%s: %s' % (type(error).__name__, error)))
    else:
        send(event, context, 'SUCCESS')
