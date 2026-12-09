"""Contract test for the quicklaunch gateway probes (ANY-3011).

The gateway's `GET /` is a READINESS route: 503 while draining and 503 for as
long as a metered gateway holds no entitlement lease. `GET /livez` is 200
whenever the process can serve and checks no dependency. Why each case is here:
  - the gateway container's HealthCheck decides ECS container replacement (and
    trips the deployment circuit breaker) within minutes of a cold start, so it
    probes /livez, never a route a missing lease turns into a 503;
  - the ALB target group decides rotation (and, past the service grace period,
    replacement of a task that stays unready), so it keeps the readiness route.

Run: python3 ci/test-quicklaunch-gateway-probe.py
"""
import os, re, sys

TPL = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   'aws', 'anyray-quicklaunch.template.yaml')
SRC = open(TPL).read()

failures = []


def check(label, ok, detail=''):
    if ok:
        print('  ok:', label)
    else:
        print('  FAIL:', label, ('- ' + detail) if detail else '', file=sys.stderr)
        failures.append(label)


def resource_block(name):
    m = re.search(r'(?m)^  %s:\n(.*?)(?=^  [A-Za-z][A-Za-z0-9]*:\n|\Z)' % re.escape(name), SRC, re.S)
    return m.group(1) if m else ''


def container_block(task, name):
    """One entry of ContainerDefinitions, comments stripped."""
    parts = re.split(r'(?m)^        - Name: ', task)
    for part in parts[1:]:
        if part.split('\n', 1)[0].strip() == name:
            return '\n'.join(l for l in part.split('\n') if not l.lstrip().startswith('#'))
    return ''


gateway = container_block(resource_block('GatewayTask'), 'gateway')
check('gateway container is found', gateway != '')
commands = re.findall(r"(?m)^\s+HealthCheck:\n\s+Command: \[CMD-SHELL, '(.*)'\]$", gateway)
check('gateway container declares one HealthCheck', len(commands) == 1, repr(commands))
command = commands[0].replace("''", "'") if commands else ''
check('container probe fetches /livez and exits on its status',
      "fetch('http://localhost:8787/livez').then(r=>process.exit(r.ok?0:1))" in command, command)

tg = resource_block('GatewayTg')
check('ALB target group keeps the readiness route', re.search(r'(?m)^\s+HealthCheckPath: /$', tg) is not None)

if failures:
    sys.exit(1)
