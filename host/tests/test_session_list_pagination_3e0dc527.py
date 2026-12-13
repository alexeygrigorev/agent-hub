"""sessions list cursor-walk restart bound (intake 3e0dc527).

A concurrent native change aborts one walk with HTTP 409
native_inventory_changed; the walk restarts, but a persistently changing
inventory still fails loudly after a bounded number of restarts instead of
spinning forever.
"""
import argparse
from unittest.mock import patch

import pytest

from agent_hub_host import session_control as sc


def parse(*args):
    parser = argparse.ArgumentParser()
    sc.add_commands(parser.add_subparsers(dest='cmd'))
    return parser.parse_args(['sessions', *args])


def test_list_still_fails_after_bounded_restarts():
    gen_a = {'machine_id': 'm', 'snapshot_id': 's1', 'fresh': True, 'complete': True}
    gen_b = dict(gen_a, snapshot_id='s2')
    pages = []
    for _ in range(sc.LIST_PAGINATION_RESTARTS + 1):
        pages.append({'sessions': [{'id': 'a'}], 'next_cursor': 'c1', 'native_inventories': [gen_a]})
        pages.append({'sessions': [], 'next_cursor': None, 'native_inventories': [gen_b]})
    with patch.object(sc, 'request', side_effect=list(pages)):
        with pytest.raises(ValueError, match='Native inventory changed'):
            sc.execute(parse('list', '--all'))
