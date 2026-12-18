"""Model map: which model id each family name means right now (docs/MODEL-MAP.md)."""
import argparse
import json
from urllib.parse import quote, urlencode

from . import intake

BASE = '/api/model-map'
STATUSES = ('active', 'disabled', 'retired')


def add_commands(sub):
    parser = sub.add_parser('models', help='Model map: family name -> current latest model id; '
                                           'update with `hub models set-latest <family> <model-id>`')
    parser.add_argument('--json', action='store_true', help='Print the raw JSON response')
    commands = parser.add_subparsers(dest='models_cmd')
    listing = commands.add_parser('list', help='List every family with its latest model id, engine and status')
    show = commands.add_parser('show', help='Show one family')
    show.add_argument('family')
    resolve = commands.add_parser('resolve', help='Show the model id a name resolves to right now')
    resolve.add_argument('name')
    latest = commands.add_parser('set-latest', help='Set the latest model id of a family (operator); '
                                                    'new families also need --engine')
    latest.add_argument('family')
    latest.add_argument('model', help='Exact model id, e.g. gpt-6.2-sol')
    latest.add_argument('--engine', help='Engine that launches the family (required for a new family)')
    latest.add_argument('--status', choices=STATUSES)
    latest.add_argument('--alias', action='append', help='Another name for the family; repeat to set several')
    latest.add_argument('--note')
    for command in (listing, show, resolve, latest):
        command.add_argument('--json', action='store_true', default=argparse.SUPPRESS, help='Print the raw JSON response')


def _row(family):
    route = '' if family.get('routable') else '  (no enabled policy route)'
    return f"{family['family']:<16} {family['latest_model']:<42} {family['engine']:<12} {family['status']}{route}"


def render(result):
    """Plain table for a listing, one line for a single family or a resolution."""
    if isinstance(result.get('families'), list):
        header = f"{'FAMILY':<16} {'LATEST MODEL':<42} {'ENGINE':<12} STATUS"
        return '\n'.join([f"model map version {result.get('version')}", header, *map(_row, result['families'])])
    if isinstance(result.get('family'), dict):
        return _row(result['family'])
    if result.get('resolved') is True:
        return f"{result['name']} -> {result['model']} ({result['engine']}, {result['status']})"
    if result.get('warning') == 'not_latest_model':
        return (f"{result['name']} is not a family name and is not the current {result['family']} model; "
                f"the latest is {result['latest_model']}")
    return f"{result.get('name')} is not a family name; it is used as an exact model id"


def execute(args):
    command = args.models_cmd or 'list'
    if command == 'list':
        return intake.request('GET', BASE)
    if command == 'show':
        return intake.request('GET', BASE + '/' + quote(args.family.lower(), safe=''))
    if command == 'resolve':
        return intake.request('GET', BASE + '/resolve?' + urlencode({'name': args.name}))
    payload = {'latest_model': args.model}
    for field in ('engine', 'status', 'note'):
        if getattr(args, field) is not None:
            payload[field] = getattr(args, field)
    if args.alias is not None:
        payload['aliases'] = [alias.lower() for alias in args.alias]
    return intake.request('PUT', BASE + '/' + quote(args.family.lower(), safe=''), payload)


def main(args):
    result = execute(args)
    print(json.dumps(result, indent=2, ensure_ascii=True) if args.json else render(result))
