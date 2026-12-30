#!/usr/bin/env python3
"""Contract of the two AWS Marketplace EKS templates and their Lambda code. Needs helm and node."""
import base64
import contextlib
import copy
import importlib.util
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS = os.path.join(ROOT, 'aws', 'marketplace-eks')
HELM = os.environ.get('HELM', 'helm')
REGISTRY = '709825985650.dkr.ecr.us-east-1.amazonaws.com/example-seller'
CHART_VERSION = '9.8.7'
EXISTING, NEW = 'existing-cluster', 'new-cluster'
STACK_ID = 'arn:aws:cloudformation:eu-west-1:123456789012:stack/anyray/00000000-0000-0000-0000-000000000000'
ROLE_ARN = 'arn:aws:iam::123456789012:role/anyray-eks/anyray/installer'
SECRET_VALUES = {
    'admin-token': 'ar-adm-synthetic0000',
    'optimizer-token': 'synthetic-optimizer',
    'content-key': 'synthetic-content-key',
    'pseudonym-salt': 'synthetic-salt',
    'db-url': 'postgresql://postgres:synthetic-db-password@db.example:5432/postgres?sslmode=verify-full',
    'deployment': 'adt_synthetic-token',
}


class Missing(Exception):
    pass


class Calls:
    """A stand-in for one boto3 client: records calls, answers from a table."""

    exceptions = types.SimpleNamespace(ResourceExistsException=type('Exists', (Exception,), {}),
                                       ResourceInUseException=type('InUse', (Exception,), {}),
                                       ResourceNotFoundException=type('NotFound', (Exception,), {}))

    def __init__(self, log, service, answers):
        self.log, self.service, self.answers = log, service, answers

    def __getattr__(self, operation):
        def call(**kwargs):
            self.log.append((self.service, operation, kwargs))
            answer = self.answers.get((self.service, operation), {})
            return answer(**kwargs) if callable(answer) else copy.deepcopy(answer)
        return call


class Aws:
    def __init__(self, answers=None):
        self.log, self.answers, self.store = [], dict(answers or {}), {}
        self.answers.setdefault(('secretsmanager', 'create_secret'), self.create_secret)
        self.answers.setdefault(('secretsmanager', 'put_secret_value'), self.put_secret_value)
        self.answers.setdefault(('secretsmanager', 'describe_secret'), lambda SecretId: {'ARN': self.arn(SecretId)})
        self.answers.setdefault(('secretsmanager', 'get_secret_value'), self.get_secret_value)

    def arn(self, name):
        return 'arn:aws:secretsmanager:eu-west-1:123456789012:secret:%s-AbC123' % name

    def create_secret(self, Name, SecretString):
        if Name in self.store:
            raise Calls.exceptions.ResourceExistsException()
        self.store[Name] = SecretString
        return {'ARN': self.arn(Name)}

    def put_secret_value(self, SecretId, SecretString):
        self.store[SecretId] = SecretString
        return {}

    def get_secret_value(self, SecretId):
        name = SecretId.split(':secret:')[-1].replace('-AbC123', '')
        if name not in self.store:
            raise Calls.exceptions.ResourceNotFoundException(SecretId)
        return {'SecretString': self.store[name]}

    def client(self, service, **kwargs):
        return Calls(self.log, service, self.answers)

    def made(self, operation):
        return [kwargs for _, op, kwargs in self.log if op == operation]


def load_function(name, aws):
    fake = types.ModuleType('boto3')
    fake.client = aws.client
    fake.session = types.SimpleNamespace(Session=lambda: types.SimpleNamespace(client=aws.client))
    saved = sys.modules.get('boto3')
    sys.modules['boto3'] = fake
    try:
        spec = importlib.util.spec_from_file_location('fn_' + name, os.path.join(TOOLS, name + '.py'))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        if saved is None:
            del sys.modules['boto3']
        else:
            sys.modules['boto3'] = saved
    return module


def invoke(module, kind, props, remaining=900):
    sent = []
    module.send = lambda event, context, status, data=None, reason='': sent.append(
        {'status': status, 'data': data or {}, 'reason': reason})
    context = types.SimpleNamespace(log_stream_name='log', get_remaining_time_in_millis=lambda: remaining * 1000)
    event = {'RequestType': kind, 'ResourceProperties': props, 'StackId': STACK_ID, 'RequestId': 'r',
             'LogicalResourceId': 'Resource', 'ResponseURL': 'https://example.invalid'}
    output = io.StringIO()
    with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
        module.handler(event, context)
    assert len(sent) == 1, sent
    return dict(sent[0], log=output.getvalue())


class Kube:
    def __init__(self):
        self.objects, self.calls = {}, []

    def request(self, method, path, body=None, content_type='application/json'):
        path = path.split('?')[0]
        self.calls.append((method, path))
        if method == 'GET':
            if path.endswith('/pods'):
                return 200, {'items': self.objects.get(path, [])}
            if path.endswith('/events'):
                return 200, {'items': self.objects.get(path, [])}
            return (200, self.objects[path]) if path in self.objects else (404, {'message': 'not found'})
        if method == 'POST':
            self.objects['%s/%s' % (path, body['metadata']['name'])] = body
        elif method == 'PATCH':
            self.objects[path] = body
        elif method == 'DELETE':
            self.objects.pop(path, None)
        return 200, body or {}


HELM_STUB = '''#!%s
import json, os, sys
args = sys.argv[1:]
with open(os.environ['STUB_LOG'], 'a') as log:
    entry = {'args': args}
    if 'login' in args:
        entry['stdin'] = sys.stdin.read()
    if '--values' in args:
        entry['values'] = json.load(open(args[args.index('--values') + 1]))
    log.write(json.dumps(entry) + '\\n')
if args[0] == os.environ.get('STUB_FAIL'):
    sys.stderr.write('Error: context deadline exceeded ' + os.environ.get('STUB_ECHO', '') + '\\n')
    sys.exit(1)
''' % sys.executable


class Deploy:
    """The deploy function with Kubernetes, AWS and helm replaced."""

    def __init__(self, test):
        self.aws = Aws({('eks', 'describe_cluster'): {'cluster': {
            'endpoint': 'https://cluster.invalid', 'certificateAuthority': {'data': 'Y2E='}}},
            ('ecr', 'get_authorization_token'): {'authorizationData': [
                {'authorizationToken': base64.b64encode(b'AWS:synthetic-pull-password').decode()}]}})
        for name, value in SECRET_VALUES.items():
            self.aws.store['anyray/anyray/' + name] = value
        self.module = load_function('deploy_function', self.aws)
        self.kube = Kube()
        folder = tempfile.mkdtemp()
        test.addCleanup(shutil.rmtree, folder)
        self.helm = os.path.join(folder, 'helm')
        with open(self.helm, 'w') as f:
            f.write(HELM_STUB)
        os.chmod(self.helm, 0o755)
        self.stub_log = os.path.join(folder, 'log')
        os.environ['STUB_LOG'] = self.stub_log
        self.module.WORK = folder
        self.module.fetch_helm = lambda: self.helm
        self.module.eks_token = lambda cluster, region: 'synthetic-kube-token'
        self.module.Kube = lambda endpoint, ca, token: self.kube
        test.addCleanup(setattr, self.module.time, 'sleep', self.module.time.sleep)
        self.module.time.sleep = lambda seconds: None

    def helm_runs(self):
        if not os.path.exists(self.stub_log):
            return []
        with open(self.stub_log) as f:
            return [json.loads(line) for line in f]


def deploy_props(kind, **over):
    secret = lambda name: 'arn:aws:secretsmanager:eu-west-1:123456789012:secret:anyray/anyray/%s-AbC123' % name
    props = {
        'ServiceToken': 'x', 'ClusterName': 'synthetic', 'Region': 'eu-west-1', 'RoleArn': ROLE_ARN,
        'AdminTokenArn': secret('admin-token'), 'OptimizerTokenArn': secret('optimizer-token'),
        'ContentKeyArn': secret('content-key'), 'SaltArn': secret('pseudonym-salt'),
        'DbUrlArn': secret('db-url'), 'DeploymentTokenArn': secret('deployment'),
        'ContentMode': 'encrypted', 'EnableBedrock': 'true',
    }
    if kind == EXISTING:
        props.update(Install='false', TemporaryAccess='true')
    else:
        props.update(Install='true', ChartRef='oci://%s/anyray' % REGISTRY, ChartVersion=CHART_VERSION,
                     Values=json.dumps({'gateway': {'replicas': 1}}),
                     GatewayTargetGroupArn='arn:tg/gateway', ConsoleTargetGroupArn='arn:tg/console')
    props.update(over)
    return props


NS = '/api/v1/namespaces/anyray'
TGB = '/apis/eks.amazonaws.com/v1/namespaces/anyray/targetgroupbindings'


class DeployFunction(unittest.TestCase):
    def test_new_cluster_writes_secrets_installs_and_binds_the_load_balancer(self):
        run = Deploy(self)
        result = invoke(run.module, 'Create', deploy_props(NEW))
        self.assertEqual(result['status'], 'SUCCESS', result)
        app = run.kube.objects[NS + '/secrets/anyray-secrets']['stringData']
        self.assertEqual(app['ANYRAY_DEPLOYMENT_TOKEN'], SECRET_VALUES['deployment'])
        self.assertEqual(app['ANYRAY_PSEUDONYM_SALT'], SECRET_VALUES['pseudonym-salt'])
        self.assertEqual(app['ANYRAY_PROVIDER_KEY_BEDROCK'], 'task-role')
        self.assertEqual(run.kube.objects[NS + '/secrets/anyray-database']['stringData'],
                         {'DATABASE_URL': SECRET_VALUES['db-url']})
        login, install = run.helm_runs()
        self.assertEqual(login['stdin'], 'synthetic-pull-password')
        self.assertNotIn('synthetic-pull-password', ' '.join(login['args']))
        self.assertEqual(install['args'][:4], ['upgrade', '--install', 'anyray', 'oci://%s/anyray' % REGISTRY])
        for flag in ('--wait', '--timeout', '--version'):
            self.assertIn(flag, install['args'])
        self.assertNotIn('--set', install['args'])
        self.assertEqual(install['values'], {'gateway': {'replicas': 1}})
        bindings = {path.rsplit('/', 1)[1]: body['spec'] for path, body in run.kube.objects.items()
                    if path.startswith(TGB)}
        self.assertEqual(bindings['anyray-gateway'], {
            'serviceRef': {'name': 'gateway', 'port': 8787}, 'targetType': 'ip', 'targetGroupARN': 'arn:tg/gateway'})
        self.assertEqual(bindings['anyray-console']['serviceRef'], {'name': 'anyray-proxy', 'port': 3000})
        self.assertEqual(run.aws.made('create_access_entry'), [])

    def test_no_secret_value_reaches_the_log_the_arguments_or_the_response(self):
        run = Deploy(self)
        result = invoke(run.module, 'Create', deploy_props(NEW))
        shown = result['log'] + json.dumps(result['data']) + json.dumps(run.helm_runs()[1:])
        for value in list(SECRET_VALUES.values()) + ['synthetic-kube-token', 'synthetic-pull-password']:
            self.assertNotIn(value, shown)

    def test_bedrock_off_writes_no_bedrock_marker(self):
        run = Deploy(self)
        invoke(run.module, 'Create', deploy_props(NEW, EnableBedrock='false'))
        self.assertNotIn('ANYRAY_PROVIDER_KEY_BEDROCK',
                         run.kube.objects[NS + '/secrets/anyray-secrets']['stringData'])

    def test_a_failed_install_fails_with_the_pod_reason(self):
        run = Deploy(self)
        run.kube.objects[NS + '/pods'] = [{'metadata': {'name': 'anyray-gateway-abc'}, 'status': {
            'containerStatuses': [{'name': 'gateway', 'ready': False, 'state': {'waiting': {
                'reason': 'ImagePullBackOff', 'message': 'synthetic pull refused'}}}]}}]
        run.kube.objects[NS + '/events'] = [{'type': 'Warning', 'reason': 'FailedScheduling',
                                             'message': 'no nodes available'}]
        os.environ['STUB_FAIL'], os.environ['STUB_ECHO'] = 'upgrade', SECRET_VALUES['db-url']
        self.addCleanup(os.environ.pop, 'STUB_FAIL', None)
        self.addCleanup(os.environ.pop, 'STUB_ECHO', None)
        result = invoke(run.module, 'Create', deploy_props(NEW))
        self.assertEqual(result['status'], 'FAILED')
        for part in ('helm', 'context deadline exceeded', 'anyray-gateway-abc', 'ImagePullBackOff',
                     'synthetic pull refused', 'FailedScheduling'):
            self.assertIn(part, result['reason'])
        self.assertNotIn('synthetic-db-password', result['reason'] + result['log'])
        self.assertLessEqual(len(result['reason']), 1000)
        self.assertEqual([p for p in run.kube.objects if p.startswith(TGB)], [])

    def test_a_running_but_unready_gateway_points_at_the_lease(self):
        run = Deploy(self)
        run.kube.objects[NS + '/pods'] = [{'metadata': {'name': 'anyray-gateway-abc'}, 'status': {
            'containerStatuses': [{'name': 'gateway', 'ready': False, 'state': {'running': {}}}]}}]
        os.environ['STUB_FAIL'] = 'upgrade'
        self.addCleanup(os.environ.pop, 'STUB_FAIL', None)
        reason = invoke(run.module, 'Create', deploy_props(NEW))['reason']
        self.assertIn('entitlement lease', reason)

    def test_the_helm_timeout_leaves_time_to_answer_cloudformation(self):
        run = Deploy(self)
        invoke(run.module, 'Create', deploy_props(NEW), remaining=500)
        args = run.helm_runs()[1]['args']
        self.assertEqual(args[args.index('--timeout') + 1], '320s')

    def test_existing_cluster_writes_secrets_only_and_keeps_no_access(self):
        run = Deploy(self)
        result = invoke(run.module, 'Create', deploy_props(EXISTING))
        self.assertEqual(result['status'], 'SUCCESS', result)
        self.assertEqual(run.helm_runs(), [])
        self.assertIn(NS + '/secrets/anyray-secrets', run.kube.objects)
        self.assertEqual([p for p in run.kube.objects if p.startswith(TGB)], [])
        access = [op for service, op, _ in run.aws.log if service == 'eks' and 'access' in op]
        self.assertEqual(access, ['create_access_entry', 'associate_access_policy', 'delete_access_entry'])
        self.assertEqual(run.aws.made('create_access_entry')[0]['principalArn'], ROLE_ARN)

    def test_access_is_removed_when_the_work_fails(self):
        run = Deploy(self)
        run.kube.objects[NS + '/secrets/anyray-secrets'] = {'metadata': {'name': 'anyray-secrets'}}
        result = invoke(run.module, 'Create', deploy_props(EXISTING))
        self.assertEqual(result['status'], 'FAILED')
        self.assertIn('anyray-secrets', result['reason'])
        self.assertEqual(len(run.aws.made('delete_access_entry')), 1)

    def test_secrets_of_another_install_are_never_overwritten(self):
        for name in ('anyray-secrets', 'anyray-database'):
            run = Deploy(self)
            foreign = {'metadata': {'name': name, 'labels': {'anyray.ai/stack': 'another'}}}
            run.kube.objects['%s/secrets/%s' % (NS, name)] = foreign
            result = invoke(run.module, 'Create', deploy_props(NEW))
            self.assertEqual(result['status'], 'FAILED')
            self.assertIn(name, result['reason'])
            self.assertEqual(run.kube.objects['%s/secrets/%s' % (NS, name)], foreign)
            self.assertNotIn('PATCH', [method for method, _ in run.kube.calls])

    def test_a_stack_update_rewrites_its_own_secrets(self):
        run = Deploy(self)
        invoke(run.module, 'Create', deploy_props(NEW))
        self.assertEqual(invoke(run.module, 'Update', deploy_props(NEW))['status'], 'SUCCESS')

    def test_deleting_the_existing_cluster_stack_touches_nothing_in_the_cluster(self):
        run = Deploy(self)
        result = invoke(run.module, 'Delete', deploy_props(EXISTING))
        self.assertEqual(result['status'], 'SUCCESS')
        self.assertEqual(run.kube.calls, [])
        self.assertEqual(run.helm_runs(), [])
        self.assertEqual({op for _, op, _ in run.aws.log}, {'delete_access_entry'})

    def test_deleting_the_new_cluster_stack_uninstalls_first(self):
        run = Deploy(self)
        invoke(run.module, 'Create', deploy_props(NEW))
        os.remove(run.stub_log)
        self.assertEqual(invoke(run.module, 'Delete', deploy_props(NEW))['status'], 'SUCCESS')
        uninstall, = run.helm_runs()
        self.assertEqual(uninstall['args'][:2], ['uninstall', 'anyray'])
        self.assertIn('--wait', uninstall['args'])
        self.assertEqual([p for p in run.kube.objects if p.startswith(TGB)], [])

    def test_delete_succeeds_when_there_is_nothing_to_reach(self):
        run = Deploy(self)
        run.aws.answers[('eks', 'describe_cluster')] = lambda **kw: (_ for _ in ()).throw(Missing('gone'))
        self.assertEqual(invoke(run.module, 'Delete', deploy_props(NEW))['status'], 'SUCCESS')

    def test_the_cluster_token_is_a_presigned_identity_call_bound_to_the_cluster(self):
        import boto3
        from urllib.parse import parse_qs, urlsplit
        for name, value in (('AWS_ACCESS_KEY_ID', 'AKIDSYNTHETIC'), ('AWS_SECRET_ACCESS_KEY', 'synthetic')):
            self.addCleanup(os.environ.pop, name, None)
            os.environ[name] = value
        module = load_function('deploy_function', Aws())
        module.boto3 = boto3
        token = module.eks_token('synthetic-cluster', 'eu-west-1')
        self.assertTrue(token.startswith('k8s-aws-v1.'))
        body = token.split('.', 1)[1]
        url = urlsplit(base64.urlsafe_b64decode(body + '=' * (-len(body) % 4)).decode())
        self.assertEqual(url.netloc, 'sts.eu-west-1.amazonaws.com')
        query = parse_qs(url.query)
        self.assertEqual(query['Action'], ['GetCallerIdentity'])
        self.assertIn('x-k8s-aws-id', query['X-Amz-SignedHeaders'][0].split(';'))

    def test_the_helm_download_is_checked(self):
        module = load_function('deploy_function', Aws())
        self.assertRegex(module.HELM_URL, r'^https://get\.helm\.sh/helm-v3\.\d+\.\d+-linux-amd64\.tar\.gz$')
        self.assertRegex(module.HELM_SHA256, r'^[0-9a-f]{64}$')
        module.WORK = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, module.WORK)
        self.addCleanup(setattr, module.urllib.request, 'urlopen', module.urllib.request.urlopen)
        module.urllib.request.urlopen = lambda url, **kw: io.BytesIO(b'not helm')
        with self.assertRaisesRegex(Exception, 'checksum'):
            module.fetch_helm()


def cluster_answer(**over):
    vpc = {'vpcId': 'vpc-synthetic', 'subnetIds': ['subnet-a', 'subnet-b'], 'clusterSecurityGroupId': 'sg-cluster',
           'endpointPublicAccess': True, 'publicAccessCidrs': ['0.0.0.0/0'], 'endpointPrivateAccess': False}
    cluster = {'status': 'ACTIVE', 'arn': 'arn:aws:eks:eu-west-1:123456789012:cluster/synthetic',
               'accessConfig': {'authenticationMode': 'API_AND_CONFIG_MAP'}, 'resourcesVpcConfig': vpc,
               'identity': {'oidc': {'issuer': 'https://oidc.eks.eu-west-1.amazonaws.com/id/ABC123'}}}
    for key, value in over.items():
        (vpc if key in vpc else cluster)[key] = value
    return {'cluster': cluster}


PROVIDER = 'arn:aws:iam::123456789012:oidc-provider/oidc.eks.eu-west-1.amazonaws.com/id/ABC123'


class SetupFunction(unittest.TestCase):
    def setup_function_with(self, providers=(), client_ids=('sts.amazonaws.com',), **over):
        aws = Aws({('eks', 'describe_cluster'): cluster_answer(**over),
                   ('iam', 'list_open_id_connect_providers'):
                       {'OpenIDConnectProviderList': [{'Arn': a} for a in providers]},
                   ('iam', 'get_open_id_connect_provider'): {'ClientIDList': list(client_ids)}})
        return aws, load_function('setup_function', aws)

    def test_secrets_are_generated_once_and_dropped_with_the_stack(self):
        aws = Aws()
        module = load_function('setup_function', aws)
        props = {'Action': 'secrets', 'Prefix': 'anyray/anyray/'}
        first = invoke(module, 'Create', props)
        values = dict(aws.store)
        self.assertEqual(invoke(module, 'Update', props)['data'], first['data'])
        self.assertEqual(aws.store, values)
        self.assertEqual(sorted(first['data']),
                         ['AdminTokenArn', 'ContentKeyArn', 'DbMasterArn', 'OptimizerTokenArn', 'SaltArn'])
        self.assertTrue(values['anyray/anyray/admin-token'].startswith('ar-adm-'))
        for value in values.values():
            self.assertNotIn(value, json.dumps(first['data']) + first['log'])
        invoke(module, 'Delete', props)
        self.assertEqual(len(aws.made('delete_secret')), 5)

    def test_the_database_url_verifies_the_server_certificate(self):
        aws = Aws()
        aws.store['anyray/anyray/db-master'] = json.dumps({'username': 'postgres', 'password': 'p@ss/word'})
        module = load_function('setup_function', aws)
        result = invoke(module, 'Create', {'Action': 'database-url', 'Prefix': 'anyray/anyray/',
                                           'MasterSecretArn': aws.arn('anyray/anyray/db-master'),
                                           'DbHost': 'db.example'})
        self.assertEqual(aws.store['anyray/anyray/db-url'],
                         'postgresql://postgres:p%40ss%2Fword@db.example:5432/postgres?sslmode=verify-full')
        self.assertNotIn('word', json.dumps(result['data']) + result['log'])

    def test_cluster_facts_come_from_the_cluster(self):
        aws, module = self.setup_function_with(providers=[PROVIDER])
        data = invoke(module, 'Create', {'Action': 'cluster', 'ClusterName': 'synthetic'})['data']
        self.assertEqual(data, {'SubnetIds': 'subnet-a,subnet-b', 'ClusterSecurityGroupId': 'sg-cluster',
                                'OidcIssuer': 'oidc.eks.eu-west-1.amazonaws.com/id/ABC123',
                                'OidcProviderArn': PROVIDER, 'VpcId': 'vpc-synthetic'})
        self.assertEqual(aws.made('create_open_id_connect_provider'), [])

    def test_a_missing_identity_provider_is_created_and_never_deleted(self):
        aws, module = self.setup_function_with()
        props = {'Action': 'cluster', 'ClusterName': 'synthetic'}
        invoke(module, 'Create', props)
        self.assertEqual(aws.made('create_open_id_connect_provider'), [
            {'Url': 'https://oidc.eks.eu-west-1.amazonaws.com/id/ABC123', 'ClientIDList': ['sts.amazonaws.com']}])
        del aws.log[:]
        invoke(module, 'Delete', props)
        self.assertEqual(aws.log, [])

    def test_clusters_the_stack_cannot_work_with_are_refused_readably(self):
        cases = (
            ({'authenticationMode': None, 'accessConfig': {'authenticationMode': 'CONFIG_MAP'}}, 'access entries'),
            ({'status': 'CREATING'}, 'ACTIVE'),
            ({'endpointPublicAccess': False}, 'InstallerSubnetIds'),
            ({'publicAccessCidrs': ['203.0.113.0/24']}, 'InstallerSubnetIds'),
        )
        for over, expected in cases:
            over.pop('authenticationMode', None)
            _, module = self.setup_function_with(providers=[PROVIDER], **over)
            result = invoke(module, 'Create', {'Action': 'cluster', 'ClusterName': 'synthetic'})
            self.assertEqual(result['status'], 'FAILED', expected)
            self.assertIn(expected, result['reason'])
        aws, module = self.setup_function_with(providers=[PROVIDER], endpointPublicAccess=False)
        aws.answers.update(network_answers())
        result = invoke(module, 'Create', {'Action': 'cluster', 'ClusterName': 'synthetic',
                                           'InstallerSubnetIds': 'subnet-a,subnet-b'})
        self.assertEqual(result['status'], 'SUCCESS', result)
        _, module = self.setup_function_with(providers=[PROVIDER], client_ids=['other'])
        result = invoke(module, 'Create', {'Action': 'cluster', 'ClusterName': 'synthetic'})
        self.assertIn('sts.amazonaws.com', result['reason'])


def network_answers(route=None, vpc='vpc-synthetic', zones=('a', 'b')):
    route = {'NatGatewayId': 'nat-synthetic'} if route is None else route
    routes = [{'DestinationCidrBlock': '10.0.0.0/16', 'GatewayId': 'local', 'State': 'active'},
              dict({'DestinationCidrBlock': '0.0.0.0/0', 'State': 'active'}, **route)]
    return {('ec2', 'describe_subnets'): lambda SubnetIds: {'Subnets': [
                {'SubnetId': s, 'VpcId': vpc, 'AvailabilityZone': z} for s, z in zip(SubnetIds, zones)]},
            ('ec2', 'describe_route_tables'): {'RouteTables': [{'Routes': routes}]}}


class NetworkCheck(unittest.TestCase):
    PROPS = {'Action': 'network', 'VpcId': 'vpc-synthetic', 'SubnetIds': 'subnet-a,subnet-b'}

    def check(self, **answers):
        module = load_function('setup_function', Aws(network_answers(**answers)))
        return invoke(module, 'Create', self.PROPS)

    def test_private_subnets_with_nat_pass(self):
        self.assertEqual(self.check()['status'], 'SUCCESS')
        self.assertEqual(self.check(route={'TransitGatewayId': 'tgw-synthetic'})['status'], 'SUCCESS')

    def test_subnets_that_would_stall_the_launch_are_refused(self):
        for answers, expected in (({'route': {'GatewayId': 'igw-synthetic'}}, 'NAT'),
                                  ({'route': {'DestinationCidrBlock': '10.1.0.0/16'}}, 'NAT'),
                                  ({'vpc': 'vpc-other'}, 'vpc-synthetic'),
                                  ({'zones': ('a', 'a')}, 'Availability Zones')):
            result = self.check(**answers)
            self.assertEqual(result['status'], 'FAILED', answers)
            self.assertIn(expected, result['reason'])

    def test_setup_subnets_of_an_existing_cluster_need_nat_too(self):
        aws = Aws(dict(network_answers(route={'GatewayId': 'igw-synthetic'}), **{}))
        aws.answers[('eks', 'describe_cluster')] = cluster_answer()
        module = load_function('setup_function', aws)
        result = invoke(module, 'Create', {'Action': 'cluster', 'ClusterName': 'synthetic',
                                           'InstallerSubnetIds': 'subnet-a,subnet-b'})
        self.assertIn('NAT', result['reason'])


RELEASE = {
    'Action': 'release', 'RoleArn': 'arn:aws:iam::123456789012:role/anyray-gateway', 'HighAvailability': 'false',
    'DefaultModel': "bedrock/claude-synthetic", 'EnableBedrock': 'true', 'ContentMode': 'encrypted',
    'AllowPlaintext': 'false', 'SpendRetentionDays': '', 'SeatExclude': "bot-*,o'brien",
    'GatewayPublicUrl': 'https://anyray.example.com:8787', 'ConsolePublicUrl': 'https://anyray.example.com:3000',
    'Hsts': 'true', 'ChartRef': 'oci://%s/anyray' % REGISTRY, 'ChartVersion': CHART_VERSION,
    'DeploymentTokenSecretId': 'synthetic-token-secret',
}


def release(**over):
    module = load_function('setup_function', Aws())
    result = invoke(module, 'Create', dict(RELEASE, **over))
    assert result['status'] == 'SUCCESS', result
    return result['data']


def install_command(**over):
    return release(Command='true', **over)['InstallCommand']


class Release(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.mkdtemp()
        cls.addClassCleanup(shutil.rmtree, folder)
        cls.chart = os.path.join(folder, 'anyray')
        subprocess.run(['node', os.path.join(ROOT, 'helm', 'marketplace', 'build-chart.mjs'), '--out', cls.chart,
                        '--registry', REGISTRY.split('/')[0], '--gateway-repository', 'example-seller/gateway',
                        '--optimizer-repository', 'example-seller/optimizer',
                        '--proxy-repository', 'example-seller/proxy', '--image-tag', 'v9.8.7',
                        '--chart-version', CHART_VERSION], check=True, capture_output=True)

    def render(self, values):
        with tempfile.NamedTemporaryFile('w', suffix='.json') as f:
            f.write(values)
            f.flush()
            done = subprocess.run([HELM, 'template', 'anyray', self.chart, '--namespace', 'anyray', '-f', f.name],
                                  capture_output=True, text=True,
                                  env=dict(os.environ, KUBECONFIG='/nonexistent'))
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def documents(self, manifest):
        import yaml
        return {(d['kind'], d['metadata']['name']): d for d in yaml.safe_load_all(manifest) if d}

    def test_the_values_render_the_marketplace_chart(self):
        found = self.documents(self.render(release()['Values']))
        account = found[('ServiceAccount', 'anyray')]
        self.assertEqual(account['metadata']['annotations'],
                         {'eks.amazonaws.com/role-arn': RELEASE['RoleArn']})
        gateway = found[('Deployment', 'anyray-gateway')]['spec']
        self.assertEqual(gateway['replicas'], 1)
        self.assertEqual(gateway['template']['spec']['serviceAccountName'], 'anyray')
        env = {e['name']: e for e in gateway['template']['spec']['containers'][0]['env']}
        self.assertEqual(env['ANYRAY_DEFAULT_MODEL']['value'], 'bedrock/claude-synthetic')
        self.assertEqual(env['ANYRAY_GATEWAY_PUBLIC_URL']['value'], RELEASE['GatewayPublicUrl'])
        self.assertEqual(env['ANYRAY_HSTS']['value'], 'true')
        self.assertEqual(env['ANYRAY_SEAT_EXCLUDE']['value'], "bot-*,o'brien")
        for name in ('ANYRAY_PROVIDER_KEY_BEDROCK', 'ANYRAY_CONTENT_MODE'):
            self.assertEqual(env[name]['valueFrom']['secretKeyRef'], {'name': 'anyray-secrets', 'key': name})
        self.assertIn(('Service', 'gateway'), found)
        self.assertEqual(found[('Service', 'anyray-proxy')]['spec']['ports'][0]['port'], 3000)
        self.assertEqual([k for k, _ in found if k in ('HorizontalPodAutoscaler', 'Ingress')], [])

    def test_high_availability_runs_two_of_each(self):
        found = self.documents(self.render(release(HighAvailability='true')['Values']))
        for name in ('anyray-gateway', 'anyray-optimizer', 'anyray-proxy'):
            self.assertEqual(found[('Deployment', name)]['spec']['replicas'], 2, name)

    def test_optional_settings_stay_out_when_empty_or_off(self):
        values = json.loads(release(EnableBedrock='false', GatewayPublicUrl='', ConsolePublicUrl='',
                                    SeatExclude='', Hsts='')['Values'])
        self.render(json.dumps(values))
        self.assertNotIn('publicUrl', values['gateway'])
        self.assertNotIn('hsts', values['gateway'])
        self.assertEqual([e['name'] for e in values['gateway']['extraEnv']], ['ANYRAY_CONTENT_MODE'])

    def test_a_changed_secret_setting_restarts_the_pods(self):
        a, b = (json.loads(release(ContentMode=m)['Values'])['podAnnotations'] for m in ('encrypted', 'off'))
        self.assertNotEqual(a, b)

    def test_another_deployment_secret_restarts_the_pods(self):
        a, b = (json.loads(release(DeploymentTokenSecretId=s)['Values'])['podAnnotations'] for s in ('one', 'two'))
        self.assertNotEqual(a, b)

    def test_each_caller_gets_only_what_it_uses(self):
        self.assertEqual(sorted(release()), ['Values'])
        self.assertEqual(sorted(release(Command='true')), ['InstallCommand'])

    def test_the_command_is_one_line_that_passes_the_same_values(self):
        command = install_command()
        self.assertNotIn('\n', command)
        self.assertNotIn('--set', command)
        login, install = command.split(' && ')
        self.assertIn('--password-stdin %s' % REGISTRY.split('/')[0], login)
        words = shlex.split(install)
        self.assertEqual(words[:2], ['printf', '%s'])
        self.assertEqual(json.loads(words[2]), json.loads(release()['Values']))
        self.assertEqual(words[3:], ['|', 'helm', 'upgrade', '--install', 'anyray', RELEASE['ChartRef'],
                                     '--version', CHART_VERSION, '--namespace', 'anyray', '--values', '-'])
        self.assertLessEqual(len(command), 4096)

    def test_every_shell_hands_helm_the_values_unchanged(self):
        hostile = 'a\\nb,o\'brien,$(id),`id`,"q"'
        producer = install_command(SeatExclude=hostile).split(' && ')[1].split(' | helm ')[0]
        for shell in ('sh', 'bash', 'zsh'):
            if not shutil.which(shell):
                continue
            out = subprocess.run([shell, '-c', producer], check=True, capture_output=True, text=True,
                                 stdin=subprocess.DEVNULL, timeout=30).stdout
            self.assertEqual(json.loads(out)['gateway']['metering']['seatExclude'], hostile, shell)


def builder():
    sys.path.insert(0, TOOLS)
    import build_templates
    return build_templates


class Templates(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bt = builder()
        cls.docs = {kind: cls.bt.build(kind, registry=REGISTRY, chart_version=CHART_VERSION)
                    for kind in (EXISTING, NEW)}

    def resources(self, kind, type_):
        return {n: r for n, r in self.docs[kind]['Resources'].items()
                if isinstance(r, dict) and r.get('Type') == type_}

    def walk(self, node):
        yield node
        for child in (node.values() if isinstance(node, dict) else node if isinstance(node, list) else []):
            yield from self.walk(child)

    def test_database_secrets_and_roles_come_from_one_source(self):
        a, b = (self.docs[k] for k in (EXISTING, NEW))
        for name in ('AppSecrets', 'DeploymentTokenSecret', 'DbUrlSecret', 'SetupFn'):
            self.assertEqual(a['Resources'][name]['Properties'].get('Code', a['Resources'][name]['Properties']),
                             b['Resources'][name]['Properties'].get('Code', b['Resources'][name]['Properties']), name)
        different = {'VPCSecurityGroups'}
        self.assertEqual({k: v for k, v in a['Resources']['Db']['Properties'].items() if k not in different},
                         {k: v for k, v in b['Resources']['Db']['Properties'].items() if k not in different})
        self.assertEqual(a['Resources']['GatewayRole']['Properties']['Policies'],
                         b['Resources']['GatewayRole']['Properties']['Policies'])
        self.assertEqual(a['Resources']['DeployFn']['Properties']['Code'],
                         b['Resources']['DeployFn']['Properties']['Code'])

    def test_database_is_private_encrypted_and_snapshotted(self):
        for kind in self.docs:
            db = self.docs[kind]['Resources']['Db']
            self.assertEqual((db['DeletionPolicy'], db['UpdateReplacePolicy']), ('Snapshot', 'Snapshot'))
            self.assertIs(db['Properties']['PubliclyAccessible'], False)
            self.assertIs(db['Properties']['StorageEncrypted'], True)

    def test_parameters_carry_the_quick_launch_names_and_limits(self):
        standard = self.bt.load(self.bt.STANDARD)['Parameters']
        for kind, doc in self.docs.items():
            for name, parameter in doc['Parameters'].items():
                if name in standard:
                    for key in ('Type', 'AllowedValues', 'AllowedPattern'):
                        if name not in ('CertificateArn', 'GatewayPublicUrl', 'ConsolePublicUrl', 'DefaultModel'):
                            self.assertEqual(parameter.get(key), standard[name].get(key), (kind, name, key))
            self.assertEqual(doc['Parameters']['EnableBedrock']['Default'], 'true')
            self.assertTrue(doc['Parameters']['DefaultModel']['Default'].startswith('bedrock/claude-'))

    def test_no_parameter_output_or_property_carries_a_secret_value(self):
        for kind, doc in self.docs.items():
            for name, parameter in doc['Parameters'].items():
                self.assertNotIn('NoEcho', parameter, (kind, name))
            self.assertNotIn('DeploymentToken', doc['Parameters'])
            outputs = json.dumps(doc['Outputs'])
            for leak in ('SecretString}}', '{{resolve', 'DbUrlArn', 'DbMasterArn', 'ContentKeyArn'):
                self.assertNotIn(leak, outputs, kind)
            for name, body in doc['Resources'].items():
                if isinstance(body, dict) and body.get('Type', '').startswith(('Custom::', 'AWS::Lambda::')):
                    self.assertNotIn('{{resolve', json.dumps(body), (kind, name))

    def test_the_chart_comes_from_the_marketplace_registry_and_templates_name_no_image(self):
        for kind, doc in self.docs.items():
            text = self.bt.dump(doc)
            for foreign in ('public.ecr.aws', 'ghcr', 'docker.io', 'quay.io', ':latest'):
                self.assertNotIn(foreign, text, kind)
            release_props = doc['Resources']['Release']['Properties']
            self.assertEqual(release_props['ChartRef'], 'oci://%s/anyray' % REGISTRY)
            self.assertEqual(release_props['ChartVersion'], CHART_VERSION)

    def test_other_registries_and_moving_versions_are_refused(self):
        for kwargs in ({'registry': 'public.ecr.aws/anyray', 'chart_version': '1.2.3'},
                       {'registry': REGISTRY, 'chart_version': 'latest'},
                       {'registry': REGISTRY, 'chart_version': '1.2'},
                       {'chart_version': '1.2.3'},
                       {'registry': REGISTRY, 'chart_version': '1.2.3',
                        'test_chart': 'oci://123456789012.dkr.ecr.eu-west-1.amazonaws.com/t/anyray'}):
            with self.assertRaises(self.bt.BuildError, msg=kwargs):
                self.bt.build(NEW, **kwargs)

    def test_a_test_build_says_so(self):
        doc = self.bt.build(NEW, chart_version='1.2.3-test',
                            test_chart='oci://123456789012.dkr.ecr.eu-west-1.amazonaws.com/t/anyray')
        self.assertTrue(doc['Description'].startswith('TEST BUILD'))

    def test_pods_get_bedrock_through_the_service_account_and_nothing_else_does(self):
        for kind, doc in self.docs.items():
            trust = json.dumps(doc['Resources']['GatewayRole']['Properties']['AssumeRolePolicyDocument'])
            self.assertIn('sts:AssumeRoleWithWebIdentity', trust)
            self.assertIn('system:serviceaccount:anyray:anyray', trust)
            text = self.bt.dump(doc)
            for never in ('AWS::IAM::AccessKey', 'AWS::IAM::User', 'AWS_ACCESS_KEY_ID', 'pods.eks.amazonaws.com'):
                self.assertNotIn(never, text, kind)
            with_bedrock = [n for n, r in self.bt.roles(doc).items()
                            if 'bedrock:InvokeModel' in json.dumps(r)]
            self.assertEqual(with_bedrock, ['GatewayRole'])

    def test_every_wildcard_is_explained_and_no_policy_is_attached_without_need(self):
        for kind, doc in self.docs.items():
            self.assertEqual([w for w in self.bt.wildcards(doc) if not w['reason']], [], kind)
            managed = {n for n, r in self.bt.roles(doc).items() if 'ManagedPolicyArns' in r['Properties']}
            self.assertEqual(managed, {'ClusterRole', 'NodeRole'} if kind == NEW else set())

    def test_existing_cluster_stack_holds_nothing_inside_the_cluster(self):
        for type_ in ('AWS::EKS::Cluster', 'AWS::EKS::AccessEntry', 'AWS::IAM::OIDCProvider',
                      'AWS::ElasticLoadBalancingV2::LoadBalancer', 'AWS::EC2::VPC'):
            self.assertEqual(self.resources(EXISTING, type_), {}, type_)
        props = self.docs[EXISTING]['Resources']['Deployment']['Properties']
        self.assertEqual((props['Install'], props['TemporaryAccess']), ('false', 'true'))
        self.assertIn('InstallCommand', self.docs[EXISTING]['Outputs'])

    def test_new_cluster_installs_the_chart_itself(self):
        doc = self.docs[NEW]
        cluster = doc['Resources']['Cluster']['Properties']
        self.assertIs(cluster['ComputeConfig']['Enabled'], True)
        self.assertIs(cluster['ResourcesVpcConfig']['EndpointPrivateAccess'], True)
        self.assertEqual(cluster['AccessConfig']['AuthenticationMode'], 'API')
        self.assertEqual(doc['Resources']['Deployment']['Properties']['Install'], 'true')
        self.assertNotIn('InstallCommand', doc['Outputs'])

    def test_a_dead_function_cannot_hang_the_stack(self):
        for kind, doc in self.docs.items():
            for name, body in doc['Resources'].items():
                if isinstance(body, dict) and body.get('Type', '').startswith('Custom::'):
                    self.assertIn('ServiceTimeout', body['Properties'], (kind, name))
            for name in ('SetupFn', 'DeployFn'):
                invoke_config = doc['Resources'][name + 'Retries']['Properties']
                self.assertEqual(invoke_config['MaximumRetryAttempts'], 0)
                timeout = doc['Resources'][name]['Properties']['Timeout']
                self.assertLessEqual(timeout, 900)
            self.assertGreaterEqual(int(doc['Resources']['Deployment']['Properties']['ServiceTimeout']),
                                    doc['Resources']['DeployFn']['Properties']['Timeout'])

    def test_the_load_balancer_serves_https_to_the_allowed_ranges_only(self):
        doc = self.docs[NEW]
        standard = self.bt.load(self.bt.STANDARD)
        for listener in self.resources(NEW, 'AWS::ElasticLoadBalancingV2::Listener').values():
            self.assertEqual(listener['Properties']['Protocol'], 'HTTPS')
            self.assertTrue(listener['Properties']['SslPolicy'].startswith('ELBSecurityPolicy-TLS13'))
        self.assertIn('AllowedCidrMustNotBePublic', doc['Rules'])
        for name in ('GatewayTg', 'ProxyTg'):
            want = dict(standard['Resources'][name]['Properties'])
            have = dict(doc['Resources'][name]['Properties'])
            for props in (want, have):
                props.pop('VpcId', None)
                props.pop('Tags', None)
            self.assertEqual(have, want, name)

    def test_another_deployment_secret_reaches_the_cluster(self):
        for kind, doc in self.docs.items():
            for name in ('Release', 'Deployment'):
                self.assertEqual(doc['Resources'][name]['Properties'].get('DeploymentTokenSecretId'),
                                 {'Ref': 'DeploymentTokenSecretId'}, (kind, name))

    def test_the_installer_may_manage_its_interfaces_inside_a_vpc(self):
        for kind, doc in self.docs.items():
            policy = json.dumps(doc['Resources']['DeployFnRole']['Properties']['Policies'])
            for action in ('CreateNetworkInterface', 'DeleteNetworkInterface', 'DescribeNetworkInterfaces',
                           'DescribeSubnets', 'AssignPrivateIpAddresses', 'UnassignPrivateIpAddresses'):
                self.assertIn('"ec2:%s"' % action, policy, kind)

    def test_auto_mode_is_allowed_to_use_the_target_groups(self):
        for name in ('GatewayTg', 'ProxyTg'):
            tags = self.docs[NEW]['Resources'][name]['Properties'].get('Tags', [])
            self.assertIn({'Key': 'eks:eks-cluster-name', 'Value': {'Ref': 'Cluster'}}, tags, name)

    def test_every_reference_resolves(self):
        for kind, doc in self.docs.items():
            self.assertEqual(self.bt.reference_problems(doc), [], kind)

    def test_cfn_lint_passes(self):
        lint = shutil.which('cfn-lint', path=os.path.dirname(sys.executable) + os.pathsep + os.environ['PATH'])
        self.assertIsNotNone(lint, 'cfn-lint is not installed')
        with tempfile.TemporaryDirectory() as folder:
            for kind, doc in self.docs.items():
                path = os.path.join(folder, kind + '.yaml')
                with open(path, 'w') as f:
                    f.write(self.bt.dump(doc))
                done = subprocess.run([lint, '--regions', 'us-east-1', 'eu-west-1', 'il-central-1', '--', path],
                                      capture_output=True, text=True)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


class Inventory(unittest.TestCase):
    def test_it_covers_every_resource_type_and_role_action(self):
        bt = builder()
        import inventory
        for kind in (EXISTING, NEW):
            doc = bt.build(kind, registry=REGISTRY, chart_version=CHART_VERSION)
            found = inventory.build(doc)
            self.assertIn('AWS::RDS::DBInstance', found['resourceTypes'])
            for service in ('Amazon EKS', 'Amazon RDS', 'Amazon Bedrock', 'AWS Secrets Manager'):
                self.assertIn(service, found['services'])
            self.assertIn('cloudformation:CreateStack', found['buyerActions'])
            policy = json.dumps(found['quickLaunchPolicy'], separators=(',', ':'))
            self.assertLessEqual(len(policy), 4000)


if __name__ == '__main__':
    unittest.main()
