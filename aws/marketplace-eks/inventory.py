#!/usr/bin/env python3
"""List what a Marketplace EKS template uses, and what a buyer needs to launch it.

    python3 aws/marketplace-eks/inventory.py <built template> [--quick-launch-policy]

Buyer actions are the CloudFormation handler permissions of every resource type
(handler_permissions.json, taken from the public resource schemas) plus what the
launch itself needs. No real launch with only these actions has verified them.
"""
import argparse
import json
import os
import re
import sys

import build_templates as bt

HANDLERS = os.path.join(bt.HERE, 'handler_permissions.json')

LAUNCH_ACTIONS = tuple('cloudformation:' + a for a in (
    'CreateChangeSet', 'CreateStack', 'DeleteChangeSet', 'DeleteStack', 'DescribeChangeSet',
    'DescribeStackEvents', 'DescribeStackResources', 'DescribeStacks', 'ExecuteChangeSet', 'GetTemplate',
    'GetTemplateSummary', 'ListStacks', 'UpdateStack', 'ValidateTemplate')) + (
    'iam:CreateServiceLinkedRole', 'iam:PassRole', 'lambda:InvokeFunction',
    # The four AWS Marketplace Quick Launch asks for.
    'secretsmanager:DescribeSecret', 'secretsmanager:GetSecretValue', 'secretsmanager:ListSecrets',
    'secretsmanager:ReplicateSecretToRegions')

# Kept action by action in the short policy: a verb wildcard here would grant far more than the launch needs.
EXACT = ('iam', 'kms', 'secretsmanager', 'sts')

RESOURCE_SERVICES = {
    'CloudFormation': 'AWS CloudFormation', 'EC2': 'Amazon VPC', 'EKS': 'Amazon EKS',
    'ElasticLoadBalancingV2': 'Elastic Load Balancing', 'IAM': 'AWS IAM', 'Lambda': 'AWS Lambda',
    'Logs': 'Amazon CloudWatch Logs', 'RDS': 'Amazon RDS', 'SecretsManager': 'AWS Secrets Manager',
}
ACTION_SERVICES = {
    'aws-marketplace': 'AWS Marketplace', 'bedrock': 'Amazon Bedrock', 'bedrock-mantle': 'Amazon Bedrock',
    'ec2': 'Amazon VPC', 'ecr': 'Amazon ECR', 'eks': 'Amazon EKS', 'iam': 'AWS IAM',
    'logs': 'Amazon CloudWatch Logs', 'secretsmanager': 'AWS Secrets Manager',
}
# Used without a resource of their own.
ALWAYS = ('AWS CloudFormation', 'AWS Security Token Service', 'Amazon EKS')
EXTRA = {'new-cluster': ('AWS Certificate Manager', 'Amazon EC2', 'Amazon Route 53')}


def resources_of(doc):
    for name, body in doc['Resources'].items():
        yield from body[2].values() if name.startswith('Fn::ForEach::') else [body]


def verb_wildcards(actions):
    groups = {}
    for action in actions:
        service, name = action.split(':', 1)
        verb = re.match('[A-Z][a-z]*', name).group(0)
        key = action if service in EXACT else '%s:%s*' % (service, verb)
        groups.setdefault(key, []).append(action)
    # A lone action is shortened only when that saves real room.
    return sorted(members[0] if len(members) == 1 and len(members[0]) - len(key) < 8 else key
                  for key, members in groups.items())


def build(doc):
    with open(HANDLERS, encoding='utf-8') as f:
        handlers = json.load(f)
    types = sorted({r['Type'] for r in resources_of(doc)})
    missing = [t for t in types if t.startswith('AWS::') and t not in handlers
               and t != 'AWS::CloudFormation::WaitConditionHandle']
    if missing:
        raise bt.BuildError('no handler permissions recorded for %s' % ', '.join(missing))

    role_actions = sorted({a for role in bt.roles(doc).values()
                           for s in bt.statements(role['Properties'].get('Policies', []))
                           for a in bt.actions_of(s)})
    attached = sorted({p['Fn::Sub'].rsplit('/', 1)[1] for role in bt.roles(doc).values()
                       for p in role['Properties'].get('ManagedPolicyArns', [])})
    services = set(ALWAYS)
    if 'Cluster' in doc['Resources']:
        services.update(EXTRA['new-cluster'])
    for names, known, part in ((types, RESOURCE_SERVICES, lambda t: t.split('::')[1]),
                               (role_actions, ACTION_SERVICES, lambda a: a.split(':')[0])):
        for item in names:
            if item.startswith('Custom::'):
                continue
            if part(item) not in known:
                raise bt.BuildError('no service name recorded for %s' % item)
            services.add(known[part(item)])

    buyer = sorted(set(LAUNCH_ACTIONS).union(*(handlers.get(t, []) for t in types)))
    return {
        'resourceTypes': types,
        'services': sorted(services),
        'roleActions': role_actions,
        'managedPolicies': attached,
        'buyerActions': buyer,
        'quickLaunchPolicy': {'Version': '2012-10-17', 'Statement': [
            {'Effect': 'Allow', 'Action': verb_wildcards(buyer), 'Resource': '*'}]},
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description='Inventory of a built Marketplace EKS template.')
    parser.add_argument('template')
    parser.add_argument('--quick-launch-policy', action='store_true',
                        help='print only the compact policy for the Quick Launch permissions field')
    args = parser.parse_args(argv)
    found = build(bt.load(args.template))
    if args.quick_launch_policy:
        print(json.dumps(found['quickLaunchPolicy'], separators=(',', ':')))
    else:
        print(json.dumps(found, indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main())
