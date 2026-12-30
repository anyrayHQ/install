"""Custom resources that only call AWS: secrets, database URL, facts about a cluster, chart values."""
import hashlib
import json
import secrets as rnd
import shlex
import traceback
import urllib.parse
import urllib.request

import boto3

NAMES = {'ContentKeyArn': 'content-key', 'OptimizerTokenArn': 'optimizer-token', 'AdminTokenArn': 'admin-token',
         'SaltArn': 'pseudonym-salt', 'DbMasterArn': 'db-master'}


class Refused(Exception):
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


def app_secrets(props, kind):
    sm = boto3.client('secretsmanager')
    prefix = props['Prefix']
    if kind == 'Delete':
        for name in NAMES.values():
            try:
                sm.delete_secret(SecretId=prefix + name, ForceDeleteWithoutRecovery=True)
            except Exception:
                print('could not delete secret', prefix + name)
        return {}

    def ensure(name, value):
        # Never overwritten: the content key and the salt must stay the same for the life of the database.
        try:
            return sm.create_secret(Name=name, SecretString=value())['ARN']
        except sm.exceptions.ResourceExistsException:
            return sm.describe_secret(SecretId=name)['ARN']

    values = {
        'content-key': lambda: rnd.token_hex(32),
        'optimizer-token': lambda: rnd.token_hex(32),
        'admin-token': lambda: 'ar-adm-' + rnd.token_hex(16),
        'pseudonym-salt': lambda: rnd.token_hex(32),
        'db-master': lambda: json.dumps({'username': 'postgres', 'password': rnd.token_hex(32)}),
    }
    return {attribute: ensure(prefix + name, values[name]) for attribute, name in NAMES.items()}


def database_url(props, kind):
    sm = boto3.client('secretsmanager')
    name = props['Prefix'] + 'db-url'
    if kind == 'Delete':
        try:
            sm.delete_secret(SecretId=name, ForceDeleteWithoutRecovery=True)
        except Exception:
            print('could not delete secret', name)
        return {}
    master = json.loads(sm.get_secret_value(SecretId=props['MasterSecretArn'])['SecretString'])

    def quote(text):
        return urllib.parse.quote(text, safe='')

    url = 'postgresql://%s:%s@%s:5432/postgres?sslmode=verify-full' % (
        quote(master['username']), quote(master['password']), props['DbHost'])
    try:
        arn = sm.create_secret(Name=name, SecretString=url)['ARN']
    except sm.exceptions.ResourceExistsException:
        sm.put_secret_value(SecretId=name, SecretString=url)
        arn = sm.describe_secret(SecretId=name)['ARN']
    return {'DbUrlArn': arn}


def check_private_subnets(vpc_id, subnet_ids, zones=1):
    """A function or node in a subnet without NAT cannot answer, and the stack would only time out."""
    ec2 = boto3.client('ec2')
    subnets = ec2.describe_subnets(SubnetIds=subnet_ids)['Subnets']
    if any(s['VpcId'] != vpc_id for s in subnets):
        raise Refused('subnets %s must all belong to %s' % (', '.join(subnet_ids), vpc_id))
    if len({s['AvailabilityZone'] for s in subnets}) < zones:
        raise Refused('subnets %s must be in %d Availability Zones' % (', '.join(subnet_ids), zones))
    for subnet_id in subnet_ids:
        tables = ec2.describe_route_tables(
            Filters=[{'Name': 'association.subnet-id', 'Values': [subnet_id]}])['RouteTables']
        if not tables:
            tables = ec2.describe_route_tables(Filters=[
                {'Name': 'vpc-id', 'Values': [vpc_id]},
                {'Name': 'association.main', 'Values': ['true']}])['RouteTables']
        if not any(route.get('DestinationCidrBlock') == '0.0.0.0/0' and route.get('State') == 'active'
                   and not route.get('GatewayId', '').startswith('igw-')
                   for table in tables for route in table['Routes']):
            raise Refused('subnet %s has no route to the internet through a NAT gateway' % subnet_id)


def private_network(props, kind):
    if kind != 'Delete':
        check_private_subnets(props['VpcId'], props['SubnetIds'].split(','), zones=2)
    return {}


def cluster_facts(props, kind):
    if kind == 'Delete':
        return {}
    name = props['ClusterName']
    cluster = boto3.client('eks').describe_cluster(name=name)['cluster']
    if cluster['status'] != 'ACTIVE':
        raise Refused('cluster %s is %s; it must be ACTIVE' % (name, cluster['status']))
    mode = cluster.get('accessConfig', {}).get('authenticationMode')
    if mode not in ('API', 'API_AND_CONFIG_MAP'):
        raise Refused('cluster %s does not use EKS access entries: set its authentication mode to '
                      'API_AND_CONFIG_MAP, then create the stack again' % name)
    network = cluster['resourcesVpcConfig']
    open_to_all = network.get('endpointPublicAccess') and '0.0.0.0/0' in network.get('publicAccessCidrs', [])
    if not props.get('InstallerSubnetIds') and not open_to_all:
        raise Refused('the API endpoint of cluster %s is not open to this stack: set InstallerSubnetIds to two '
                      'private subnets of the cluster VPC that have a NAT gateway' % name)
    if props.get('InstallerSubnetIds'):
        check_private_subnets(network['vpcId'], props['InstallerSubnetIds'].split(','))

    issuer = cluster['identity']['oidc']['issuer'].split('//', 1)[1]
    _, partition, _, _, account = cluster['arn'].split(':')[:5]
    provider = 'arn:%s:iam::%s:oidc-provider/%s' % (partition, account, issuer)
    iam = boto3.client('iam')
    existing = [p['Arn'] for p in iam.list_open_id_connect_providers()['OpenIDConnectProviderList']]
    if provider not in existing:
        # Left in place on delete: other roles of the account may come to rely on it.
        iam.create_open_id_connect_provider(Url='https://' + issuer, ClientIDList=['sts.amazonaws.com'])
    elif 'sts.amazonaws.com' not in iam.get_open_id_connect_provider(OpenIDConnectProviderArn=provider)['ClientIDList']:
        raise Refused('the IAM OIDC provider of cluster %s lacks the audience sts.amazonaws.com; add it' % name)
    return {'VpcId': network['vpcId'], 'SubnetIds': ','.join(network['subnetIds']),
            'ClusterSecurityGroupId': network['clusterSecurityGroupId'],
            'OidcIssuer': issuer, 'OidcProviderArn': provider}


def chart_values(props):
    replicas = 2 if props['HighAvailability'] == 'true' else 1
    names = ['ANYRAY_CONTENT_MODE']
    if props['EnableBedrock'] == 'true':
        names.append('ANYRAY_PROVIDER_KEY_BEDROCK')
    gateway = {
        'replicas': replicas,
        'defaultModel': props['DefaultModel'],
        'allowPlaintext': props['AllowPlaintext'],
        'spendRetentionDays': props['SpendRetentionDays'],
        'extraEnv': [{'name': n, 'valueFrom': {'secretKeyRef': {'name': 'anyray-secrets', 'key': n}}}
                     for n in sorted(names)],
    }
    for key, prop in (('publicUrl', 'GatewayPublicUrl'), ('consolePublicUrl', 'ConsolePublicUrl'), ('hsts', 'Hsts')):
        if props.get(prop):
            gateway[key] = props[prop]
    if props['SeatExclude']:
        gateway['metering'] = {'seatExclude': props['SeatExclude']}
    # Pods read the Secret only at start, so a changed setting has to change the pod template.
    watched = '|'.join(props[k] for k in ('ContentMode', 'EnableBedrock', 'DeploymentTokenSecretId'))
    settings = hashlib.sha256(watched.encode()).hexdigest()[:16]
    return {
        'podAnnotations': {'anyray.ai/settings': settings},
        'serviceAccount': {'create': True, 'name': 'anyray',
                           'annotations': {'eks.amazonaws.com/role-arn': props['RoleArn']}},
        'gateway': gateway,
        'optimizer': {'replicas': replicas},
        'proxy': {'replicas': replicas},
        # The smallest instance class the template picks allows about this many.
        'postgres': {'external': {'maxConnections': 190}},
    }


def release(props, kind):
    if kind == 'Delete':
        return {}
    values = json.dumps(chart_values(props), separators=(',', ':'), sort_keys=True)
    if props.get('Command') != 'true':
        return {'Values': values}
    chart = props['ChartRef']
    host = chart[len('oci://'):].split('/')[0]
    command = ('aws ecr get-login-password --region %s | helm registry login --username AWS --password-stdin %s'
               ' && printf %%s %s | helm upgrade --install anyray %s --version %s --namespace anyray --values -'
               % (host.split('.')[3], host, shlex.quote(values), chart, props['ChartVersion']))
    return {'InstallCommand': command}


ACTIONS = {'secrets': app_secrets, 'database-url': database_url, 'cluster': cluster_facts, 'release': release,
           'network': private_network}


def handler(event, context):
    try:
        props = event['ResourceProperties']
        data = ACTIONS[props['Action']](props, event['RequestType'])
    except Refused as refusal:
        send(event, context, 'FAILED', reason=str(refusal))
    except Exception as error:
        traceback.print_exc()
        send(event, context, 'FAILED', reason='%s: %s' % (type(error).__name__, error))
    else:
        send(event, context, 'SUCCESS', data)
