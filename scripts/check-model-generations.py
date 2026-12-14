#!/usr/bin/env python3
"""Check that Hub model policy and routing use the latest discovered generation per engine."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_POLICY = ROOT / 'config' / 'model-policy.json'
DEFAULT_ROUTING = ROOT / 'config' / 'model-routing.json'
MODEL_GEN_RE = re.compile(r'^(.*?)(\d+(?:\.\d+)*)(?:-(.+))?$')

# Shared routes between config/model-policy.json (server) and config/model-routing.json (CLI allowlist).
SHARED_ROUTE_PAIRS = (
    ('codex-sol-medium', 'sol'),
    ('codex-luna-max', 'luna'),
    ('claude-sonnet-medium', 'sonnet'),
    ('claude-fable-5-2', 'claude-fable-5-2'),
    ('go-muse', 'muse'),
    ('glm-flash-zcodex', 'glm-flash-zcodex'),
    ('pgx-glm53-flash', 'pgx-glm53-flash'),
    ('antigravity-hydrogen-medium', 'antigravity-hydrogen-medium'),
    ('antigravity-carbon-medium', 'antigravity-carbon-medium'),
    ('antigravity-neon-low', 'antigravity-neon-low'),
    ('antigravity-neon-medium', 'antigravity-neon-medium'),
    ('antigravity-neon-high', 'antigravity-neon-high'),
    ('antigravity-neon-xhigh', 'antigravity-neon-xhigh'),
    ('antigravity-orchestrator-neon', 'antigravity-orchestrator-neon'),
)


def parse_model_generation(model: str) -> tuple[str, tuple[int, ...]] | None:
    """Return (family, version_tuple) for a versioned model ID, or None for unversioned aliases."""
    match = MODEL_GEN_RE.match(model.strip().lower())
    if not match:
        return None
    raw_prefix, raw_version, suffix = match.group(1), match.group(2), match.group(3) or ''
    prefix = raw_prefix.rstrip('-_')
    if not prefix:
        return None
    version = tuple(int(part) for part in raw_version.split('.'))
    family = f'{prefix}:{suffix}' if suffix else prefix
    return family, version


def compare_generations(a: tuple[int, ...], b: tuple[int, ...]) -> int:
    """Compare two numeric generation tuples (>0 when a is newer than b)."""
    width = max(len(a), len(b))
    pa = a + (0,) * (width - len(a))
    pb = b + (0,) * (width - len(b))
    return (pa > pb) - (pa < pb)


def select_latest_generation(models: list[str]) -> dict[str, str]:
    """Return {family: newest_model_id} from a list of discovered model IDs."""
    best: dict[str, tuple[tuple[int, ...], str]] = {}
    for model in models:
        parsed = parse_model_generation(model)
        if not parsed:
            continue
        family, version = parsed
        current = best.get(family)
        if current is None or compare_generations(version, current[0]) > 0:
            best[family] = (version, model)
    return {family: model for family, (_, model) in best.items()}


def discover_codex_models(cache_path: Path | None = None) -> list[str]:
    """Read visible Codex model slugs from models_cache.json if present."""
    candidates: list[Path] = []
    if cache_path is not None:
        candidates.append(cache_path)
    elif os.environ.get('CODEX_MODELS_CACHE'):
        candidates.append(Path(os.environ['CODEX_MODELS_CACHE']))
    else:
        home = Path.home()
        candidates.append(home / '.codex' / 'models_cache.json')
        managed = home / '.config' / 'agent-hub' / 'managed-engines'
        if managed.is_dir():
            candidates.extend(sorted(managed.glob('shared-codex-*/home/.codex/models_cache.json')))

    discovered: list[str] = []
    seen: set[str] = set()
    for path in candidates:
        if not path.is_file():
            continue
        try:
            payload = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        for row in payload.get('models', []):
            if not isinstance(row, dict):
                continue
            if row.get('visibility') != 'list':
                continue
            slug = row.get('slug')
            if isinstance(slug, str) and slug and slug not in seen:
                seen.add(slug)
                discovered.append(slug)
        if discovered:
            break
    return discovered


def discover_engine_models(
    codex_cache: Path | None = None,
    discovered_json: Path | None = None,
) -> dict[str, list[str]]:
    """Discover available models per engine from local caches or an explicit snapshot."""
    if discovered_json is not None:
        raw = json.loads(discovered_json.read_text(encoding='utf-8'))
        return {str(k).lower(): [str(m) for m in v] for k, v in raw.items() if isinstance(v, list)}
    codex_models = discover_codex_models(codex_cache)
    return {'codex': codex_models} if codex_models else {}


def _is_explicit_versioned_id(route_id: str, model: str) -> bool:
    """True when route_id itself pins a specific version (e.g. muse-spark-1-2-contributor)."""
    normalized_id = route_id.strip().lower().replace('-', '.')
    parsed = parse_model_generation(model)
    if not parsed:
        return False
    ver_str = '.'.join(str(part) for part in parsed[1])
    return ver_str in normalized_id


def check_model_generations(
    policy_path: Path = DEFAULT_POLICY,
    routing_path: Path = DEFAULT_ROUTING,
    discovered: dict[str, list[str]] | None = None,
) -> list[str]:
    """Validate latest-generation invariants across policy, routing, and discovered models."""
    errors: list[str] = []
    policy = json.loads(policy_path.read_text(encoding='utf-8'))
    routing = json.loads(routing_path.read_text(encoding='utf-8'))

    policy_by_id = {row['id']: row for row in policy.get('candidates', []) if isinstance(row, dict) and 'id' in row}
    routing_by_id = {row['id']: row for row in routing.get('models', []) if isinstance(row, dict) and 'id' in row}

    for policy_id, routing_id in SHARED_ROUTE_PAIRS:
        p = policy_by_id.get(policy_id)
        r = routing_by_id.get(routing_id)
        if not p:
            errors.append(f'config/model-policy.json missing shared route {policy_id!r}')
            continue
        if not r:
            errors.append(f'config/model-routing.json missing shared route {routing_id!r}')
            continue
        if p.get('model') != r.get('model'):
            errors.append(
                f'model mismatch between config/model-policy.json {policy_id!r} ({p.get("model")!r}) '
                f'and config/model-routing.json {routing_id!r} ({r.get("model")!r})'
            )
        if p.get('effort') != r.get('effort'):
            errors.append(
                f'effort mismatch between config/model-policy.json {policy_id!r} ({p.get("effort")!r}) '
                f'and config/model-routing.json {routing_id!r} ({r.get("effort")!r})'
            )

    # Known/discovered models per engine -> latest per family.
    engine_pools: dict[str, list[str]] = {}
    for row in policy.get('candidates', []):
        if row.get('enabled', True):
            engine = str(row.get('engine', '')).lower()
            engine_pools.setdefault(engine, []).append(str(row.get('model', '')))
    for row in routing.get('models', []):
        engine = str(row.get('engine', '')).lower()
        engine_pools.setdefault(engine, []).append(str(row.get('model', '')))
    if discovered:
        for engine, models in discovered.items():
            engine_pools.setdefault(engine.lower(), []).extend(models)

    latest_by_engine = {engine: select_latest_generation(models) for engine, models in engine_pools.items()}

    for row in policy.get('candidates', []):
        if not row.get('enabled', True):
            continue
        engine = str(row.get('engine', '')).lower()
        model = str(row.get('model', ''))
        parsed = parse_model_generation(model)
        if not parsed:
            continue
        family, version = parsed
        latest_model = latest_by_engine.get(engine, {}).get(family)
        if latest_model:
            latest_parsed = parse_model_generation(latest_model)
            if latest_parsed and compare_generations(latest_parsed[1], version) > 0:
                errors.append(
                    f'config/model-policy.json {row["id"]!r} ({engine}) pins older generation {model!r}; '
                    f'latest discovered for {family} is {latest_model!r}'
                )
        if re.match(r'^gpt-\d+(?:\.\d+)*-(?:sol|astra)$', model, re.I) and row.get('effort') not in ('low', 'medium'):
            errors.append(f'config/model-policy.json {row["id"]!r} ({model}) must use low/medium effort, got {row.get("effort")!r}')

    for row in routing.get('models', []):
        engine = str(row.get('engine', '')).lower()
        model = str(row.get('model', ''))
        route_id = str(row.get('id', ''))
        if _is_explicit_versioned_id(route_id, model):
            continue
        parsed = parse_model_generation(model)
        if not parsed:
            continue
        family, version = parsed
        latest_model = latest_by_engine.get(engine, {}).get(family)
        if latest_model:
            latest_parsed = parse_model_generation(latest_model)
            if latest_parsed and compare_generations(latest_parsed[1], version) > 0:
                errors.append(
                    f'config/model-routing.json {route_id!r} ({engine}) pins older generation {model!r}; '
                    f'latest discovered for {family} is {latest_model!r}'
                )
        if re.match(r'^gpt-\d+(?:\.\d+)*-(?:sol|astra)$', model, re.I) and row.get('effort') not in ('low', 'medium'):
            errors.append(f'config/model-routing.json {route_id!r} ({model}) must use low/medium effort, got {row.get("effort")!r}')

    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--policy', type=Path, default=DEFAULT_POLICY)
    parser.add_argument('--routing', type=Path, default=DEFAULT_ROUTING)
    parser.add_argument('--codex-cache', type=Path)
    parser.add_argument('--discovered-json', type=Path)
    args = parser.parse_args(argv)
    discovered = discover_engine_models(codex_cache=args.codex_cache, discovered_json=args.discovered_json)
    errors = check_model_generations(args.policy, args.routing, discovered)
    if errors:
        for err in errors:
            print(f'check-model-generations: FAIL: {err}', file=sys.stderr)
        return 1
    engines = sorted(discovered) if discovered else ['committed-catalog']
    print(f'check-model-generations: OK (checked against {", ".join(engines)})')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
