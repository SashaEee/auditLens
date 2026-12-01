"""Проверяет привязки сценариев к обоим графам и собирает карту доменов."""
import argparse
import json
from pathlib import Path

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--update-passports', action='store_true')
args = parser.parse_args()
root = Path('.ua')
knowledge = json.loads((root / 'knowledge-graph.json').read_text())
structural = json.loads(Path('graphify-out/graph.json').read_text())
lookup = {n['id']: n for n in knowledge['nodes']}
symbols = {(n.get('source_file'), n.get('label', '').removesuffix('()')): n['id']
           for n in structural['nodes']}
graph = dict(knowledge, kind='domain', nodes=[], edges=[], layers=[], tour=[])


def node(key, kind, name, summary, **extra):
    graph['nodes'].append(dict(id=key, type=kind, name=name, summary=summary,
                               tags=[key.split(':')[1]], complexity='moderate', **extra))


def edge(source, target, kind, weight, **extra):
    graph['edges'].append(dict(source=source, target=target, type=kind,
                               weight=weight, direction='forward', **extra))


for block in Path(__file__).with_name('domains.txt').read_text().strip().split('\n\n'):
    header, *steps = block.splitlines()
    slug, name, entry, rule, limit = header.split('|')
    domain, flow = f'domain:{slug}', f'flow:{slug}'
    node(domain, 'domain', name, rule, domainMeta={'businessRules': [rule]})
    node(flow, 'flow', name, entry, domainMeta={'entryPoint': entry,
         'entryType': 'cli' if entry.startswith('CLI') else 'http'})
    edge(domain, flow, 'contains_flow', 1)
    passport = [f'# {name}', f'Домен: `{domain}`; сценарий: `{flow}`.',
                '## Назначение и вход', f'{name}: опорный сценарий для проверки изменений. Вход: {entry}.',
                '## Правило', rule, '## Шаги и точки проверки',
                'Строки ниже показывают ключевые точки сценария, а не гарантированную последовательность вызовов для всех веток.']
    for i, step in enumerate(steps, 1):
        ref, description = step.strip().split('|', 1)
        path, function = ref.split(':', 1)
        path = f'src/bank_audit/{path}'
        key = f'function:{path}:{function}'
        if key not in lookup or (path, function) not in symbols:
            raise SystemExit(f'Нет символа в одном из графов: {ref}. Обновите карту сценариев.')
        start, end = lookup[key]['lineRange']
        step_id = f'step:{slug}:stage-{i}'
        node(step_id, 'step', description, description, filePath=path, lineRange=[start, end])
        edge(flow, step_id, 'flow_step', i / len(steps))
        passport.append(f'- **{description}.** [`{path}:{start}`](../../../{path}#L{start}); '
                        f'Graphify: `{symbols[path, function]}`; Understand: `{step_id}`.')
    passport += ['## Ограничения и проверка', limit]
    path = Path(f'docs/specs/domains/{slug}.md')
    text = '\n\n'.join(passport) + '\n'
    if args.update_passports:
        path.write_text(text)
    elif path.read_text() != text:
        raise SystemExit(f'Устарел паспорт {path}. Пересоберите с --update-passports и проверьте diff.')

for source, target, reason in [
    ('reviews', 'assistant', 'Отчёт использует собственные данные корпуса отзывов.'),
    ('market', 'reviews', 'Сбор источников нормализует отзывы наряду с офферами.'),
    ('knowledge', 'assistant', 'Помощник передаёт найденные документы в очередь индексации.'),
]:
    edge(f'domain:{source}', f'domain:{target}', 'cross_domain', .6, description=reason)
(root / 'domain-graph.json').write_text(json.dumps(graph, ensure_ascii=False, indent=1))
print(f"Карта доменов: {len(graph['nodes'])} узлов, {len(graph['edges'])} связей")
