"""Contract tests for the AWS Marketplace template variant.

aws/marketplace/build_template.py derives the variant from the standard
quick-launch template. These tests build it with a placeholder Marketplace
registry, resolve it for every network, topology and availability choice, run
its inline Lambdas against fakes, and prove each guard by breaking the input.

Run: python3 ci/test-marketplace-template.py   (needs PyYAML, see aws/marketplace/requirements.txt)
"""
import contextlib, copy, itertools, json, os, re, subprocess, sys, tempfile, types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS = os.path.join(ROOT, 'aws', 'marketplace')
SOURCE = os.path.join(ROOT, 'aws', 'anyray-quicklaunch.template.yaml')
sys.path.insert(0, TOOLS)
sys.dont_write_bytecode = True

import build_template as bt  # noqa: E402
import inventory  # noqa: E402

REGISTRY = '709825985650.dkr.ecr.us-east-1.amazonaws.com/example-seller'
TAG = 'v9.8.7'
TOKEN_ARN = 'arn:aws:secretsmanager:eu-west-1:123456789012:secret:marketplace-deployment-synthetic-AbC123'
CERT = 'arn:aws:acm:eu-west-1:123456789012:certificate/00000000-0000-0000-0000-000000000000'
SOURCE_BYTES = open(SOURCE, 'rb').read()

fails = []


def check(name, ok, detail=''):
    print(('  ok   ' if ok else '  FAIL ') + name + ('' if ok else '  <<< %s' % (detail,)))
    if not ok:
        fails.append(name)


@contextlib.contextmanager
def section(title):
    print('== %s ==' % title)
    try:
        yield
    except Exception as e:
        check('%s: section ran to the end' % title, False, repr(e))


def resources(doc, kind=None):
    return {n: r for n, r in doc['Resources'].items()
            if isinstance(r, dict) and (kind is None or r.get('Type') == kind)}


def raises(name, fn, expect=''):
    try:
        fn()
    except bt.VariantError as e:
        check(name, expect.lower() in str(e).lower(), 'raised, but: %s' % e)
        return
    except Exception as e:
        check(name, False, 'wrong exception %r' % e)
        return
    check(name, False, 'accepted')


def build(source=None, **kw):
    args = {'registry': REGISTRY, 'tag': TAG}
    args.update(kw)
    return bt.build(source if source is not None else bt.load(SOURCE), **args)


SRC = bt.load(SOURCE)
DOC = build()
RES = DOC['Resources']
PARAMS = DOC['Parameters']
text = bt.dump(DOC)


NO_VALUE = object()


class Stack:
    def __init__(self, doc, overrides):
        self.doc = doc
        self.params = {k: v.get('Default') for k, v in doc['Parameters'].items()}
        self.params.update(overrides)
        self._cond = {}
        self.resources = {}
        for name, body in doc['Resources'].items():
            if name.startswith('Fn::ForEach::'):
                var, _, fragment = body
                (key, res), = fragment.items()
                if 'Condition' in res and not self.cond(res['Condition']):
                    continue
                for i, value in enumerate(self.params['AllowedCidr']):
                    logical = key.replace('&{%s}' % var, str(i))
                    self.resources[logical] = self.resolve(replace_ref(res, var, value))
                continue
            if 'Condition' in body and not self.cond(body['Condition']):
                continue
            self.resources[name] = self.resolve(body)
        self.outputs = {k: self.resolve(v) for k, v in doc['Outputs'].items()
                        if 'Condition' not in v or self.cond(v['Condition'])}

    def cond(self, name):
        if name not in self._cond:
            self._cond[name] = self.truth(self.doc['Conditions'][name])
        return self._cond[name]

    def value(self, node):
        if isinstance(node, dict) and 'Ref' in node:
            return self.params[node['Ref']]
        return node

    def truth(self, node):
        (k, v), = node.items()
        if k == 'Condition':
            return self.cond(v)
        if k == 'Fn::Equals':
            return self.value(v[0]) == self.value(v[1])
        if k == 'Fn::Not':
            return not self.truth(v[0])
        if k == 'Fn::And':
            return all(self.truth(x) for x in v)
        if k == 'Fn::Or':
            return any(self.truth(x) for x in v)
        if k == 'Fn::Contains':
            return self.value(v[1]) in self.value(v[0])
        raise ValueError(k)

    def resolve(self, node):
        if isinstance(node, list):
            return [x for x in (self.resolve(x) for x in node) if x is not NO_VALUE]
        if isinstance(node, dict):
            if list(node) == ['Fn::If']:
                name, yes, no = node['Fn::If']
                return self.resolve(yes if self.cond(name) else no)
            if node == {'Ref': 'AWS::NoValue'}:
                return NO_VALUE
            out = {k: self.resolve(v) for k, v in node.items()}
            return {k: v for k, v in out.items() if v is not NO_VALUE}
        return node

    def of_type(self, kind):
        return {n: r for n, r in self.resources.items() if r['Type'] == kind}


def replace_ref(node, var, value):
    if isinstance(node, list):
        return [replace_ref(x, var, value) for x in node]
    if isinstance(node, dict):
        if node == {'Ref': var}:
            return value
        return {k: replace_ref(v, var, value) for k, v in node.items()}
    return node


def broken_rules(doc, overrides):
    """AssertDescriptions of every rule this parameter set violates."""
    params = {k: v.get('Default') for k, v in doc['Parameters'].items()}
    params.update(overrides)
    probe = Stack({'Parameters': doc['Parameters'], 'Conditions': {}, 'Resources': {}, 'Outputs': {}}, overrides)
    out = []
    for rule in doc.get('Rules', {}).values():
        if 'RuleCondition' in rule and not probe.truth(rule['RuleCondition']):
            continue
        out += [a['AssertDescription'] for a in rule['Assertions'] if not probe.truth(a['Assert'])]
    return out


def refs(node, out):
    if isinstance(node, list):
        for x in node:
            refs(x, out)
    elif isinstance(node, dict):
        for k, v in node.items():
            if k == 'Ref':
                out.add(v)
            elif k == 'Fn::GetAtt':
                out.add(v[0])
            elif k == 'Fn::Sub':
                text, local = (v, {}) if isinstance(v, str) else (v[0], v[1])
                out.update(m.split('.')[0] for m in re.findall(r'\$\{([^!}][^}]*)\}', text)
                           if m.split('.')[0] not in local)
                refs(local, out)
            else:
                refs(v, out)
    return out


HOME = {'Topology': 'home', 'AllowedCidr': ['203.0.113.0/24'], 'CertificateArn': CERT,
        'GatewayPublicUrl': 'https://anyray.example.com:8787',
        'ConsolePublicUrl': 'https://anyray.example.com:3000', 'DeploymentTokenSecretId': TOKEN_ARN}
REGION = dict(HOME, Topology='region', RegionToken='arr_e30.synthetic', ConsolePublicUrl='',
              DeploymentTokenSecretId='')
EXISTING = {'NetworkMode': 'existing', 'VpcId': 'vpc-0a1b2c3d', 'SubnetA': 'subnet-0a1b2c3d',
            'SubnetB': 'subnet-1a1b2c3d'}


def env_of(stack, task, container):
    c = next(c for c in stack.resources[task]['Properties']['ContainerDefinitions'] if c['Name'] == container)
    return ({e['Name']: e.get('Value') for e in c.get('Environment', [])},
            {e['Name']: e['ValueFrom'] for e in c.get('Secrets', [])})


def statements(stack, role):
    out = []
    for p in stack.resources[role]['Properties'].get('Policies', []):
        out += p['PolicyDocument']['Statement']
    return out


def actions(stmts):
    return {a for s in stmts for a in ([s['Action']] if isinstance(s['Action'], str) else s['Action'])}


def task_role(stack, task):
    r = stack.resources[task]['Properties'].get('TaskRoleArn')
    return r['Fn::GetAtt'][0] if r else None


def images(doc):
    return [c['Image'] for r in resources(doc, 'AWS::ECS::TaskDefinition').values()
            for c in r['Properties']['ContainerDefinitions']]


with section('every image comes from the given registry at the given tag'):
    check('five containers, exact images',
          sorted(images(DOC)) == sorted([REGISTRY + '/gateway:' + TAG] * 2 + [REGISTRY + '/optimizer:' + TAG] * 2
                                        + [REGISTRY + '/proxy:' + TAG]), images(DOC))
    named = build(repositories={'gateway': 'anyray-gw', 'optimizer': 'anyray-opt', 'proxy': 'anyray-proxy'})
    check('per-service repository names apply', sorted(set(images(named))) == sorted(
        REGISTRY + '/' + r + ':' + TAG for r in ('anyray-gw', 'anyray-opt', 'anyray-proxy')), images(named))
    for foreign in ('public.ecr.aws', 'ghcr', 'docker.io', 'quay.io', 'ImageTag'):
        check('output never mentions %s' % foreign, foreign.lower() not in text.lower())

    for bad in ('latest', 'stable', 'policy-stable', 'v1.10', '1.10.1', 'v1.10.1-rc1', '', 'v1.10.1\n'):
        raises('moving or malformed tag %r is refused' % bad, lambda: build(tag=bad), 'tag')
    for bad in (None, '', 'public.ecr.aws/anyray', 'ghcr.io/anyray',
                '123456789012.dkr.ecr.us-east-1.amazonaws.com/example-seller',
                '709825985650.dkr.ecr.us-east-1.amazonaws.com.example.com/x',
                '709825985650.dkr.ecr.us-east-1.amazonaws.com', REGISTRY + '/'):
        raises('registry %r is refused' % bad, lambda: build(registry=bad), 'registry')
    raises('a repository name cannot smuggle a tag', lambda: build(repositories={'gateway': 'g:latest'}), 'repository')

    test_build = build(registry=None, test_public_registry=True)
    check('a test build uses the public registry', all(i.startswith('public.ecr.aws/anyray/') for i in images(test_build)))
    check('a test build says so', 'TEST BUILD' in test_build['Description']
          and test_build['Metadata']['AnyrayBuild'] == 'test-public-registry')
    check('a release build does not', 'TEST BUILD' not in DOC['Description']
          and DOC['Metadata']['AnyrayBuild'] == 'marketplace')
    raises('the test flag cannot be combined with a registry',
           lambda: build(test_public_registry=True), 'registry')

    mutant = copy.deepcopy(DOC)
    mutant['Resources']['ProxyTask']['Properties']['ContainerDefinitions'][0]['Image'] = 'nginx:1.27'
    raises('guard: an image outside the registry', lambda: bt.verify(mutant, registry=REGISTRY, tag=TAG), 'image')
    mutant = copy.deepcopy(DOC)
    mutant['Resources']['ProxyTask']['Properties']['ContainerDefinitions'][0]['Image'] = REGISTRY + '/proxy:latest'
    raises('guard: a moving tag', lambda: bt.verify(mutant, registry=REGISTRY, tag=TAG), 'image')
    mutant = copy.deepcopy(DOC)
    mutant['Resources']['SecretFn']['Properties']['Code']['ZipFile'] += '\n# pull ghcr.io/anyray/x\n'
    raises('guard: a foreign registry anywhere', lambda: bt.verify(mutant, registry=REGISTRY, tag=TAG), 'registry')

with section('nothing can change the version the template was built for'):
    for gone in ('ImageTag', 'EnableAutoUpdate', 'OptimizerTimeoutMs', 'Hsts', 'DeploymentToken'):
        check('no %s parameter' % gone, gone not in PARAMS)
    for gone in ('UpdaterRole', 'UpdaterFn', 'UpdaterApi', 'UpdaterIntegration', 'UpdaterRoute', 'UpdaterStage',
                 'UpdaterApiPermission', 'FollowHomeProbeRole', 'FollowHomeProbeFn', 'FollowHomeRule',
                 'FollowHomePermission', 'FollowHomeSg', 'TasksFromFollowHome'):
        check('no %s resource' % gone, gone not in RES)
    check('no updater URL, task registration or PassRole',
          not any(s in text for s in ('ANYRAY_UPDATER_URL', 'ecs:RegisterTaskDefinition', 'iam:PassRole',
                                      'ApiGatewayV2', 'charts.anyray.ai', 'Fn::ForEach::Follow')))
    for label, mutate in (
        ('an updater resource', lambda d: d['Resources'].update(UpdaterFn={'Type': 'AWS::Lambda::Function', 'Properties': {}})),
        ('a follow-home rule', lambda d: d['Resources'].update(FollowHomeRule={'Type': 'AWS::Events::Rule', 'Properties': {}})),
        ('the updater URL', lambda d: d['Resources']['GatewayTask']['Properties']['ContainerDefinitions'][0].update(
            Environment=[{'Name': 'ANYRAY_UPDATER_URL', 'Value': 'https://x'}])),
        ('the console updater turned on', lambda d: d['Resources']['ProxyTask']['Properties']['ContainerDefinitions'][0]
            ['Environment'].append({'Name': 'ANYRAY_UPDATER_ENABLED', 'Value': 'true'})),
        ('permission to register task definitions', lambda d: d['Resources']['SecretFnRole']['Properties']['Policies'][0]
            ['PolicyDocument']['Statement'].append({'Effect': 'Allow', 'Action': 'ecs:RegisterTaskDefinition', 'Resource': '*'})),
    ):
        mutant = copy.deepcopy(DOC)
        mutate(mutant)
        raises('guard: %s' % label, lambda: bt.verify(mutant, registry=REGISTRY, tag=TAG), 'updater')

with section('HTTPS only'):
    listeners = resources(DOC, 'AWS::ElasticLoadBalancingV2::Listener')
    check('two listeners, both HTTPS with the certificate and a TLS 1.2+ policy',
          set(listeners) == {'GatewayListener', 'ConsoleListener'} and all(
              r['Properties']['Protocol'] == 'HTTPS'
              and r['Properties']['Certificates'] == [{'CertificateArn': {'Ref': 'CertificateArn'}}]
              and r['Properties']['SslPolicy'] == 'ELBSecurityPolicy-TLS13-1-2-2021-06' for r in listeners.values()),
          listeners)
    for label, mutate in (
        ('a plain HTTP listener', lambda d: d['Resources']['GatewayListener']['Properties'].update(Protocol='HTTP')),
        ('a conditional protocol', lambda d: d['Resources']['ConsoleListener']['Properties'].update(
            Protocol={'Fn::If': ['Ha', 'HTTPS', 'HTTP']})),
        ('an added HTTP listener', lambda d: d['Resources'].update(Redirect={
            'Type': 'AWS::ElasticLoadBalancingV2::Listener', 'Properties': {'Protocol': 'HTTP', 'Port': 80}})),
    ):
        mutant = copy.deepcopy(DOC)
        mutate(mutant)
        raises('guard: %s' % label, lambda: bt.verify(mutant, registry=REGISTRY, tag=TAG), 'listener')
    for name in ('CertificateArn', 'GatewayPublicUrl'):
        check('%s has no default' % name, 'Default' not in PARAMS[name])
    check('a complete home passes every rule', broken_rules(DOC, HOME) == [], broken_rules(DOC, HOME))
    check('a complete region passes every rule', broken_rules(DOC, REGION) == [], broken_rules(DOC, REGION))
    for base, name, why in ((HOME, 'CertificateArn', 'certificate'), (HOME, 'GatewayPublicUrl', 'GatewayPublicUrl'),
                            (HOME, 'ConsolePublicUrl', 'ConsolePublicUrl'), (REGION, 'CertificateArn', 'certificate'),
                            (REGION, 'GatewayPublicUrl', 'GatewayPublicUrl')):
        got = broken_rules(DOC, dict(base, **{name: ''}))
        check('a %s without %s stops with a reason' % (base['Topology'], name), any(why in m for m in got), got)
    for name in ('GatewayPublicUrl', 'ConsolePublicUrl'):
        pattern = PARAMS[name]['AllowedPattern']
        check('%s refuses http' % name, not re.fullmatch(pattern, 'http://anyray.example.com')
              and re.fullmatch(pattern, 'https://anyray.example.com:8787'), pattern)
    check('0.0.0.0/0 is refused', broken_rules(DOC, dict(HOME, AllowedCidr=['0.0.0.0/0'])) != [])

with section('the deployment token is never typed'):
    token = PARAMS.get('DeploymentTokenSecretId', {})
    pattern = token.get('AllowedPattern', '$^')
    check('the parameter takes the Marketplace secret by ARN or name',
          re.fullmatch(pattern, TOKEN_ARN) and re.fullmatch(pattern, 'marketplace-deployment-synthetic'))
    check('it refuses a token value', not re.fullmatch(pattern, 'adt_synthetic'))
    check('a home without it stops with a reason',
          any('Marketplace' in m for m in broken_rules(DOC, dict(HOME, DeploymentTokenSecretId=''))))
    check('only the region token is a hidden input', [n for n, p in PARAMS.items() if p.get('NoEcho')] == ['RegionToken'])
    for label, mutate in (
        ('a token parameter', lambda d: d['Parameters'].update(DeploymentToken={'Type': 'String', 'NoEcho': True})),
        ('a parameter shaped for a token', lambda d: d['Parameters'].update(
            Cloud={'Type': 'String', 'AllowedPattern': '^adt_[A-Za-z0-9_-]+$'})),
        ('a parameter asking for the token', lambda d: d['Parameters'].update(
            Cloud={'Type': 'String', 'Description': 'Paste your deployment token.'})),
    ):
        mutant = copy.deepcopy(DOC)
        mutate(mutant)
        raises('guard: %s' % label, lambda: bt.verify(mutant, registry=REGISTRY, tag=TAG), 'token')

    home = Stack(DOC, HOME)
    _, sec = env_of(home, 'GatewayTask', 'gateway')
    check('the gateway reads the token from a secret this stack owns',
          sec['ANYRAY_DEPLOYMENT_TOKEN'] == {'Ref': 'DeploymentTokenSecret'})
    copied = home.resources['DeploymentTokenSecret']['Properties'].get('SecretString')
    check('which CloudFormation fills from the Marketplace secret, so its later deletion stops no task',
          copied == {'Fn::Sub': '{{resolve:secretsmanager:${DeploymentTokenSecretId}:SecretString}}'})
    reads = [s for s in statements(home, 'ExecutionRole') if s['Action'] == 'secretsmanager:GetSecretValue']
    check('the execution role reads only the stack\'s own secrets',
          len(reads) == 1 and {'Ref': 'DeploymentTokenSecret'} in reads[0]['Resource']
          and len(reads[0]['Resource']) == 2 and 'marketplace-deployment' not in json.dumps(home.resources['ExecutionRole']),
          reads)
    region = Stack(DOC, REGION)
    check('a region resolves no token', 'DeploymentTokenSecret' not in region.resources)

with section('no dangling reference in any combination'):
    PSEUDO = {'AWS::Region', 'AWS::StackName', 'AWS::AccountId', 'AWS::Partition', 'AWS::NoValue', 'AWS::URLSuffix'}
    matrix = itertools.product((HOME, REGION), ({}, EXISTING), ('false', 'true'), ('internet-facing', 'internal'),
                               ('true', 'false'))
    for base, network, ha, scheme, bedrock in matrix:
        stack = Stack(DOC, dict(base, **network, HighAvailability=ha, LoadBalancerScheme=scheme, EnableBedrock=bedrock,
                                EnableAutoscaling=ha))
        named_refs = refs(list(stack.resources.values()) + list(stack.outputs.values()), set())
        for r in stack.resources.values():
            d = r.get('DependsOn', [])
            named_refs.update([d] if isinstance(d, str) else d)
        dangling = sorted(n for n in named_refs if n not in stack.resources and n not in PARAMS and n not in PSEUDO)
        if dangling or broken_rules(DOC, stack.params):
            check('%s %s HA=%s %s bedrock=%s' % (base['Topology'], 'existing' if network else 'new', ha, scheme, bedrock),
                  False, dangling or broken_rules(DOC, stack.params))
    check('all 32 combinations resolve', not any(f.startswith(('home ', 'region ')) for f in fails))
    for label, mutate in (
        ('a dangling Ref', lambda d: d['Outputs']['GatewayURL'].update(Value={'Ref': 'Nope'})),
        ('a dangling GetAtt', lambda d: d['Outputs']['GatewayURL'].update(Value={'Fn::GetAtt': ['UpdaterX', 'Arn']})),
        ('a dangling Sub', lambda d: d['Outputs']['GatewayURL'].update(Value={'Fn::Sub': 'x-${Nope.Arn}'})),
        ('a dangling DependsOn', lambda d: d['Resources']['Db'].update(DependsOn=['Nope'])),
        ('an undefined condition', lambda d: d['Resources']['Db'].update(Condition='Nope')),
        ('an undefined condition in If', lambda d: d['Outputs']['GatewayURL'].update(Value={'Fn::If': ['Nope', 'a', 'b']})),
        ('a leftover unused condition', lambda d: d['Conditions'].update(Old={'Fn::Equals': ['a', 'b']})),
    ):
        mutant = copy.deepcopy(DOC)
        mutate(mutant)
        raises('guard: %s' % label, lambda: bt.verify(mutant, registry=REGISTRY, tag=TAG), 'reference')

with section('network modes'):
    SUBNET_TYPES = ('AWS::ElasticLoadBalancingV2::LoadBalancer', 'AWS::RDS::DBSubnetGroup', 'AWS::EFS::MountTarget',
                    'AWS::ECS::Service')
    PRIVATE = [{'Ref': 'PrivateSubnetA'}, {'Ref': 'PrivateSubnetB'}]
    PUBLIC = [{'Ref': 'PublicSubnetA'}, {'Ref': 'PublicSubnetB'}]
    NET = [{'Fn::GetAtt': ['Net', 'SubnetA']}, {'Fn::GetAtt': ['Net', 'SubnetB']}]


    def placements(stack):
        out = {}
        for n, r in stack.resources.items():
            p = r.get('Properties', {})
            if r['Type'] == 'AWS::ECS::Service':
                v = p['NetworkConfiguration']['AwsvpcConfiguration']
                out[n] = (v['Subnets'], v['AssignPublicIp'])
            elif r['Type'] == 'AWS::ElasticLoadBalancingV2::LoadBalancer':
                out[n] = (p['Subnets'], None)
            elif r['Type'] == 'AWS::RDS::DBSubnetGroup':
                out[n] = (p['SubnetIds'], None)
            elif r['Type'] == 'AWS::EFS::MountTarget':
                out[n] = ([p['SubnetId']], None)
        return out


    check('the subnet-taking resources are the ones checked here',
          {r['Type'] for r in RES.values() if isinstance(r, dict) and re.search(
              r'"(Subnets|SubnetIds|SubnetId)":', json.dumps(r))} - {'AWS::EC2::SubnetRouteTableAssociation',
                                                                      'AWS::EC2::NatGateway'} == set(SUBNET_TYPES))
    for base in (HOME, REGION):
        for scheme in ('internet-facing', 'internal'):
            new = placements(Stack(DOC, dict(base, LoadBalancerScheme=scheme)))
            old = placements(Stack(DOC, dict(base, LoadBalancerScheme=scheme, **EXISTING)))
            tasks = [n for n, (_, ip) in new.items() if ip]
            check('%s new %s: tasks private without public IPs' % (base['Topology'], scheme),
                  len(tasks) == (3 if base is HOME else 2) and all(new[n] == (PRIVATE, 'DISABLED') for n in tasks), new)
            check('%s new %s: database and EFS private' % (base['Topology'], scheme),
                  new['DbSubnetGroup'][0] == PRIVATE and new['EfsMountA'][0] == PRIVATE[:1]
                  and new['EfsMountB'][0] == PRIVATE[1:], new)
            check('%s new %s: load balancer subnets' % (base['Topology'], scheme),
                  new['Alb'][0] == (PRIVATE if scheme == 'internal' else PUBLIC), new['Alb'])
            check('%s existing %s: every placement in the given subnets' % (base['Topology'], scheme),
                  all(old[n][0] == (NET[:1] if n == 'EfsMountA' else NET[1:] if n == 'EfsMountB' else NET)
                      and old[n][1] in (None, 'ENABLED') for n in old), old)

    for ha, nats in (('false', 1), ('true', 2)):
        stack = Stack(DOC, dict(HOME, HighAvailability=ha))
        check('HA=%s: %d NAT gateway(s)' % (ha, nats), len(stack.of_type('AWS::EC2::NatGateway')) == nats
              and len(stack.of_type('AWS::EC2::EIP')) == nats)
        routes = stack.resources['PrivateDefaultRouteB']['Properties']['NatGatewayId']
        check('HA=%s: the second zone routes through %s' % (ha, 'its own NAT' if ha == 'true' else 'the first'),
              routes == {'Ref': 'NatB' if ha == 'true' else 'NatA'}, routes)
    new, old = Stack(DOC, HOME), Stack(DOC, dict(HOME, **EXISTING))
    check('each pair of subnets uses the two looked-up zones',
          all(new.resources[kind + 'Subnet' + z]['Properties']['AvailabilityZone'] == {'Fn::GetAtt': ['Zones', 'Zone' + z]}
              for kind in ('Public', 'Private') for z in 'AB'))
    check('no zone comes from Fn::GetAZs, which lists only zones with a default subnet',
          'Fn::GetAZs' not in json.dumps(DOC))
    check('the VPC range is a parameter and subnets are carved from it',
          new.resources['Vpc']['Properties']['CidrBlock'] == {'Ref': 'VpcCidr'}
          and all('VpcCidr' in json.dumps(r['Properties']['CidrBlock'])
                  for r in new.of_type('AWS::EC2::Subnet').values()))
    check('new looks up zones, existing checks the given ids and creates no VPC',
          'Zones' in new.resources and 'Net' not in new.resources
          and 'Net' in old.resources and 'Zones' not in old.resources
          and all({'NetFn', 'NetFnRole', 'NetFnLogGroup'} <= set(x.resources) for x in (new, old))
          and not old.of_type('AWS::EC2::VPC') and not old.of_type('AWS::EC2::NatGateway')
          and not old.of_type('AWS::EC2::Subnet'))
    for stack, mode, wanted in ((new, 'new', {'ec2:DescribeAvailabilityZones'}),
                                (old, 'existing', {'ec2:DescribeSubnets', 'ec2:DescribeRouteTables'})):
        got = {a for a in actions(statements(stack, 'NetFnRole')) if a.startswith('ec2:')}
        check('the lookup role reads only what %s mode needs' % mode, got == wanted, got)
    for name, r in new.resources.items():
        vpc = r.get('Properties', {}).get('VpcId', r.get('Properties', {}).get('Vpc'))
        if vpc is not None:
            check('%s is in the new VPC' % name, vpc == {'Ref': 'Vpc'}, vpc)
    for name, r in old.resources.items():
        vpc = r.get('Properties', {}).get('VpcId', r.get('Properties', {}).get('Vpc'))
        if vpc is not None and name != 'Net':
            check('%s is in the existing VPC' % name, vpc == {'Fn::GetAtt': ['Net', 'VpcId']}, vpc)
    for name in ('OptimizerServiceV2', 'GatewayServiceV2', 'ProxyServiceV2'):
        check('%s waits for the network routes' % name, 'NetworkReady' in RES[name]['DependsOn'])
    ready = json.dumps(new.resources['NetworkReady']['Metadata'])
    check('the routes and associations gate it',
          all(n in ready for n in ('PublicDefaultRoute', 'PrivateDefaultRouteA', 'PrivateDefaultRouteB',
                                   'PrivateAssocA', 'PrivateAssocB')), ready)
    for label, params in (('existing without ids', dict(HOME, NetworkMode='existing')),
                          ('existing with one id missing', dict(HOME, **dict(EXISTING, SubnetB=''))),
                          ('new with a VPC id', dict(HOME, VpcId='vpc-0a1b2c3d'))):
        check('%s stops with a reason' % label, broken_rules(DOC, params) != [])
    check('new is the default', PARAMS['NetworkMode']['Default'] == 'new')

with section('Bedrock through the task role'):
    genv, _ = env_of(home, 'GatewayTask', 'gateway')
    renv, _ = env_of(region, 'GatewayTask', 'gateway')
    check('Bedrock is on by default', PARAMS['EnableBedrock']['Default'] == 'true')
    source_model = SRC['Parameters']['DefaultModel']['Default']
    check('the default model is the standard one, served by Bedrock',
          PARAMS['DefaultModel']['Default'] == 'bedrock/' + source_model.split('/', 1)[1], PARAMS['DefaultModel']['Default'])
    for label, env in (('home', genv), ('region', renv)):
        check('%s: default model, Bedrock as a configured provider, HSTS' % label,
              env['ANYRAY_DEFAULT_MODEL'] == {'Ref': 'DefaultModel'} and env['ANYRAY_PROVIDER_KEY_BEDROCK'] == 'task-role'
              and env['ANYRAY_HSTS'] == 'true', env)
    off, _ = env_of(Stack(DOC, dict(HOME, EnableBedrock='false')), 'GatewayTask', 'gateway')
    check('Bedrock off configures no provider', 'ANYRAY_PROVIDER_KEY_BEDROCK' not in off)



    invoke = actions(statements(home, task_role(home, 'GatewayTask')))
    check('the gateway role invokes models and may accept a first-use model agreement',
          {'bedrock:InvokeModel', 'bedrock:InvokeModelWithResponseStream', 'aws-marketplace:Subscribe',
           'aws-marketplace:ViewSubscriptions'} <= invoke, invoke)
    agreement = [s for s in statements(home, task_role(home, 'GatewayTask')) if 'aws-marketplace:Subscribe' in actions([s])]
    check('and only when Bedrock is the caller',
          agreement[0]['Condition'] == {'StringEquals': {'aws:CalledViaLast': 'bedrock.amazonaws.com'}}, agreement)
    check('the optimizer has no Bedrock access',
          not any(a.startswith(('bedrock', 'aws-marketplace'))
                  for a in actions(statements(home, task_role(home, 'OptimizerTask')))))
    check('the console proxy has no task role', task_role(home, 'ProxyTask') is None)
    check('Bedrock off leaves the gateway role without it',
          not any(a.startswith(('bedrock', 'aws-marketplace')) for a in actions(statements(
              Stack(DOC, dict(HOME, EnableBedrock='false')), 'GatewayTaskRole'))))

with section('least privilege'):
    check('no managed policy is attached', 'ManagedPolicyArns' not in text)
    used = bt.wildcards(DOC)
    check('every * resource is listed with its reason',
          used and all(w['reason'] for w in used), [w for w in used if not w['reason']])
    mutant = copy.deepcopy(DOC)
    mutant['Resources']['SecretFnRole']['Properties']['Policies'][0]['PolicyDocument']['Statement'].append(
        {'Effect': 'Allow', 'Action': 's3:GetObject', 'Resource': '*'})
    raises('guard: an unexplained *', lambda: bt.verify(mutant, registry=REGISTRY, tag=TAG), 'wildcard')
    pulls = [s for s in statements(home, 'ExecutionRole') if 'ecr:BatchGetImage' in actions([s])]
    check('image pulls are limited to the three repositories', sorted(pulls[0]['Resource']) == [
        'arn:aws:ecr:us-east-1:709825985650:repository/example-seller/' + s for s in ('gateway', 'optimizer', 'proxy')],
        pulls)
    for role in ('NetFnRole', 'SecretFnRole'):
        stack = old if role == 'NetFnRole' else home
        logs = [s for s in statements(stack, role) if 'logs:PutLogEvents' in actions([s])]
        fn = role[:-len('Role')]
        check('%s writes only its own log group, which the stack owns' % fn,
              len(logs) == 1 and logs[0]['Resource'] == {'Fn::GetAtt': [fn + 'LogGroup', 'Arn']}
              and stack.resources[fn]['Properties']['LoggingConfig']['LogGroup'] == {'Ref': fn + 'LogGroup'}, logs)
    check('the secret function no longer tags secrets',
          'secretsmanager:TagResource' not in actions(statements(home, 'SecretFnRole')))

with section('what a buyer sees'):
    groups = DOC['Metadata']['AWS::CloudFormation::Interface']['ParameterGroups']
    labels = DOC['Metadata']['AWS::CloudFormation::Interface']['ParameterLabels']
    ordered = [p for g in groups for p in g['Parameters']]
    check('every parameter is grouped once, labelled and described',
          sorted(ordered) == sorted(PARAMS) and len(set(ordered)) == len(ordered)
          and all(p in labels and PARAMS[p].get('Description') for p in PARAMS), set(PARAMS) ^ set(ordered))
    check('the required answers come first', ordered[:5] == ['CertificateArn', 'GatewayPublicUrl', 'ConsolePublicUrl',
                                                            'AllowedCidr', 'DeploymentTokenSecretId'], ordered[:5])
    words = json.dumps([DOC['Description'], PARAMS, groups, labels, DOC['Outputs'], DOC.get('Rules')])
    for banned in ('GHCR', 'Helm', 'Kubernetes', 'Railway', 'GCP', 'Azure', 'Compose', 'Watchtower', 'monorepo',
                   'ANY-', 'LiteLLM', 'default VPC'):
        check('no buyer text mentions %s' % banned, banned.lower() not in words.lower())
    check('the outputs name the load balancer to point DNS at',
          home.outputs['LoadBalancerDnsName']['Value'] == {'Fn::GetAtt': ['Alb', 'DNSName']})
    check('the outputs repeat the https URLs', home.outputs['ConsoleURL']['Value'] == {'Ref': 'ConsolePublicUrl'}
          and home.outputs['GatewayURL']['Value'] == {'Ref': 'GatewayPublicUrl'})

with section('an edit to the standard template cannot pass silently'):


    def broken(mutate):
        doc = bt.load(SOURCE)
        mutate(doc)
        return lambda: build(doc)


    def gw(d):
        return d['Resources']['GatewayTask']['Properties']['ContainerDefinitions'][0]


    for label, mutate in (
        ('a removed parameter', lambda d: d['Parameters'].pop('ImageTag')),
        ('a new parameter', lambda d: d['Parameters'].update(NewThing={'Type': 'String'})),
        ('a removed resource', lambda d: d['Resources'].pop('UpdaterFn')),
        ('a new resource', lambda d: d['Resources'].update(NewFn={'Type': 'AWS::Lambda::Function'})),
        ('a new condition', lambda d: d['Conditions'].update(NewCond={'Fn::Equals': ['a', 'a']})),
        ('a new output', lambda d: d['Outputs'].update(New={'Value': 'x'})),
        ('a new rule', lambda d: d['Rules'].update(New={'Assertions': []})),
        ('an image from elsewhere', lambda d: gw(d).update(Image='nginx:1.27')),
        ('an added container', lambda d: d['Resources']['GatewayTask']['Properties']['ContainerDefinitions'].append(
            {'Name': 'side', 'Image': 'busybox'})),
        ('the updater entry gone from the gateway env',
         lambda d: gw(d)['Environment']['Fn::If'][2].pop(1)),
        ('a new task role permission', lambda d: d['Resources']['TaskRole']['Properties']['Policies'][0]
            ['PolicyDocument']['Statement'].append({'Effect': 'Allow', 'Action': 's3:GetObject', 'Resource': '*'})),
        ('a new execution role policy', lambda d: d['Resources']['ExecutionRole']['Properties']['ManagedPolicyArns']
            .append('arn:aws:iam::aws:policy/ReadOnlyAccess')),
        ('a new secret function permission', lambda d: d['Resources']['SecretFnRole']['Properties']['Policies'][0]
            ['PolicyDocument']['Statement'].append({'Effect': 'Allow', 'Action': 's3:GetObject', 'Resource': '*'})),
        ('a changed listener', lambda d: d['Resources']['GatewayListener']['Properties'].pop('Certificates')),
        ('a renamed lookup handler', lambda d: d['Resources']['NetFn']['Properties']['Code'].update(
            ZipFile=d['Resources']['NetFn']['Properties']['Code']['ZipFile'].replace('def handler(', 'def main('))),
        ('a renamed default-network branch', lambda d: d['Resources']['NetFn']['Properties']['Code'].update(
            ZipFile=d['Resources']['NetFn']['Properties']['Code']['ZipFile'].replace('if not given:', 'if given == []:'))),
        ('a default model from another provider', lambda d: d['Parameters']['DefaultModel'].update(Default='openai/gpt-5')),
    ):
        raises('%s fails the build' % label, broken(mutate), 'standard template')

with section('inline Lambdas'):


    class Ec2:
        calls = []

        def __getattr__(self, name):
            def call(**kw):
                self.calls.append(name)
                raise AssertionError(name)
            return call


    boto3 = types.ModuleType('boto3')
    boto3.client = lambda *a, **k: Ec2()
    sys.modules['boto3'] = boto3


    def load_lambda(name):
        ns = {}
        exec(compile(RES[name]['Properties']['Code']['ZipFile'], name, 'exec'), ns)
        sent = {}
        ns['send'] = lambda event, context, status, data=None, *rest: sent.update(
            status=status, data=data, reason=rest[-1] if rest else None, id=event.get('PhysicalResourceId'))
        return ns, sent


    ns, sent = load_lambda('NetFn')
    ns['handler']({'RequestType': 'Create', 'ResourceProperties': {'VpcId': '', 'SubnetA': '', 'SubnetB': ''}}, None)
    check('the lookup no longer falls back to the default VPC',
          sent['status'] == 'FAILED' and not Ec2.calls, (sent, Ec2.calls))


    class Zones:
        def __init__(self, *zones):
            self.zones, self.calls = zones, 0

        def describe_availability_zones(self, Filters):
            self.calls += 1
            wanted = {f['Name']: f['Values'] for f in Filters}
            return {'AvailabilityZones': [
                {'ZoneName': name, 'ZoneId': zone_id} for name, zone_id, kind, state in self.zones
                if kind in wanted.get('zone-type', [kind]) and state in wanted.get('state', [state])]}


    def zone(name, zone_id='x-az9', kind='availability-zone', state='available'):
        return name, zone_id, kind, state


    def look_up(region, zones, request='Create', **event):
        ns, sent = load_lambda('NetFn')
        ns['ec2'] = fake = Zones(*zones)
        os.environ['AWS_REGION'] = region
        ns['handler'](dict(event, RequestType=request, ResourceProperties={'Lookup': 'zones'}), None)
        return sent, fake


    sent, _ = look_up('us-east-1', [zone('us-east-1c'), zone('us-east-1-bos-1a', kind='local-zone'),
                                    zone('us-east-1a', state='impaired'), zone('us-east-1d'), zone('us-east-1b')])
    check('it picks the first two available standard zones by name',
          sent['status'] == 'SUCCESS' and sent['data'] == {'ZoneA': 'us-east-1b', 'ZoneB': 'us-east-1c'}, sent)
    kept = sent.get('id')
    sent, _ = look_up('ap-northeast-1', [zone('ap-northeast-1a', 'apne1-az3'), zone('ap-northeast-1c', 'apne1-az1'),
                                         zone('ap-northeast-1d', 'apne1-az2')])
    check('it skips a zone Fargate does not run in',
          sent['data'] == {'ZoneA': 'ap-northeast-1c', 'ZoneB': 'ap-northeast-1d'}, sent)
    sent, fake = look_up('us-east-1', [zone('us-east-1a'), zone('us-east-1d')], 'Update', PhysicalResourceId=kept)
    check('a stack update keeps the zones the subnets are in',
          sent['data'] == {'ZoneA': 'us-east-1b', 'ZoneB': 'us-east-1c'} and sent['id'] == kept and not fake.calls,
          (sent, fake.calls))
    sent, _ = look_up('us-east-1', [zone('us-east-1a')])
    check('one zone stops the launch with a reason',
          sent['status'] == 'FAILED' and 'two' in str(sent.get('reason')), sent)
    sent, fake = look_up('us-east-1', [], 'Delete')
    check('deleting the lookup calls nothing', sent['status'] == 'SUCCESS' and not fake.calls, sent)

with section('the permission inventory'):
    inv = inventory.build(DOC)
    types_used = {r['Type'] for r in Stack(DOC, HOME).resources.values()} | {
        r['Type'] for r in Stack(DOC, dict(HOME, HighAvailability='true', **EXISTING)).resources.values()}
    check('every resource type is listed', types_used <= set(inv['resourceTypes']), types_used - set(inv['resourceTypes']))
    check('every role action is listed', actions([s for r in resources(DOC, 'AWS::IAM::Role').values()
          for s in statements(Stack(DOC, dict(HOME, **EXISTING)), 'SecretFnRole')]) <= set(inv['roleActions'])
          and 'bedrock:InvokeModel' in inv['roleActions'] and 'ecr:BatchGetImage' in inv['roleActions'])
    check('services include Bedrock, ECS, RDS, Secrets Manager and NAT networking',
          {'Amazon Bedrock', 'Amazon ECS', 'Amazon RDS', 'AWS Secrets Manager', 'Amazon VPC'} <= set(inv['services']),
          inv['services'])
    quick = {'secretsmanager:ListSecrets', 'secretsmanager:DescribeSecret',
             'secretsmanager:ReplicateSecretToRegions', 'secretsmanager:GetSecretValue'}
    check('the buyer list has the four Quick Launch actions', quick <= set(inv['buyerActions']))
    check('and what CloudFormation needs for the new network',
          {'ec2:CreateVpc', 'ec2:CreateNatGateway', 'iam:CreateRole', 'iam:PassRole', 'lambda:InvokeFunction',
           'cloudformation:CreateChangeSet'} <= set(inv['buyerActions']))
    policy = inv['quickLaunchPolicy']
    compact = json.dumps(policy, separators=(',', ':'))
    granted = actions(policy['Statement'])


    def covered(action):
        return any(re.fullmatch(g.replace('*', '.*'), action) for g in granted)


    check('the Quick Launch field policy fits 4000 characters', len(compact) <= 4000, len(compact))
    check('and covers every buyer action', all(covered(a) for a in inv['buyerActions']),
          [a for a in inv['buyerActions'] if not covered(a)][:5])
    check('without a service-wide wildcard', not any(g == '*' or g.endswith(':*') for g in granted), granted)

with section('the command line'):
    with tempfile.TemporaryDirectory() as tmp:
        def cli(out, seed, *args):
            return subprocess.run([sys.executable, os.path.join(TOOLS, 'build_template.py'), '--out', out, *args],
                                  capture_output=True, text=True, env=dict(os.environ, PYTHONHASHSEED=seed))
        a, b = os.path.join(tmp, 'a.yaml'), os.path.join(tmp, 'b.yaml')
        one = cli(a, '1', '--registry', REGISTRY, '--tag', TAG)
        two = cli(b, '2', '--registry', REGISTRY, '--tag', TAG)
        check('builds', one.returncode == 0 and two.returncode == 0, one.stderr + two.stderr)
        if one.returncode == 0 and two.returncode == 0:
            check('the same inputs give the same bytes', open(a, 'rb').read() == open(b, 'rb').read())
            check('the file reads back as the built template', bt.load(a) == DOC)
            check('it fits the CloudFormation S3 size limit', os.path.getsize(a) < 460800, os.path.getsize(a))
        for label, args in (('no registry', ('--tag', TAG)), ('no tag', ('--registry', REGISTRY)),
                            ('a moving tag', ('--registry', REGISTRY, '--tag', 'latest'))):
            got = cli(os.path.join(tmp, 'c.yaml'), '1', *args)
            check('%s exits non-zero and writes nothing' % label,
                  got.returncode != 0 and not os.path.exists(os.path.join(tmp, 'c.yaml')), got.stdout + got.stderr)
    check('the standard template is untouched', open(SOURCE, 'rb').read() == SOURCE_BYTES)

print()
print('FAILED: %d' % len(fails) if fails else 'ALL PASS')
sys.exit(1 if fails else 0)
