"""Смысловой слой Understand-Anything поверх детерминированной сборки.

`save` сохраняет описания, слои, маршрут, карту сценариев и уроки из текущих `.ua/*.json`
в `.ua/overlay/` (каталог игнорируется git). `apply` накладывает их на граф, только что
собранный `build_ua.py`: топология и ID остаются из сборки, описание переносится,
лишь если файл символа не менялся с момента разметки. Изменившиеся файлы получают
базовые описания и перечисляются в отчёте — их нужно разметить заново.
"""
import argparse
import hashlib
import json
import sys
from pathlib import Path

UA = Path('.ua')
OV = UA / 'overlay'
GRAPHIFY_STATE = ('graph.json', '.graphify_semantic.json', '.graphify_labels.json',
                  '.graphify_labels.json.sig')


def load(p):
    return json.loads(Path(p).read_text())


def dump(p, data):
    Path(p).write_text(json.dumps(data, ensure_ascii=False, indent=1))


def sha(path):
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def save():
    kg = load(UA / 'knowledge-graph.json')
    OV.mkdir(exist_ok=True)
    files = sorted({n['filePath'] for n in kg['nodes']})
    dump(OV / 'knowledge.json', {
        'fileHashes': {f: sha(f) for f in files},
        'nodes': kg['nodes'],
        'edges': kg['edges'],
        'layers': kg['layers'],
        'tour': kg['tour'],
    })
    for name in ('domain-graph.json', 'code-lessons.json'):
        if (UA / name).exists():
            (OV / name).write_bytes((UA / name).read_bytes())
    (OV / 'graphify').mkdir(exist_ok=True)
    for name in GRAPHIFY_STATE:
        src = Path('graphify-out') / name
        if src.exists():
            (OV / 'graphify' / name).write_bytes(src.read_bytes())
    print(f'Слой сохранён: {len(kg["nodes"])} узлов, {len(files)} файлов')


def restore_graphify():
    """Возвращает семантику и названия сообществ Graphify до `graphify update`."""
    out = Path('graphify-out')
    out.mkdir(exist_ok=True)
    n = 0
    for name in GRAPHIFY_STATE:
        src = OV / 'graphify' / name
        if src.exists() and not (out / name).exists():
            (out / name).write_bytes(src.read_bytes())
            n += 1
    print(f'Graphify: восстановлено файлов смыслового слоя: {n}')


def apply():
    if not (OV / 'knowledge.json').exists():
        print('Смыслового слоя нет: оставлен детерминированный граф')
        return
    ov = load(OV / 'knowledge.json')
    kg = load(UA / 'knowledge-graph.json')
    fresh = {f for f, h in ov['fileHashes'].items() if h and sha(f) == h}
    stale = sorted(f for f in ov['fileHashes'] if f not in fresh and Path(f).exists())
    old = {n['id']: n for n in ov['nodes']}
    ids = {n['id'] for n in kg['nodes']}
    kept = 0
    for n in kg['nodes']:
        o = old.get(n['id'])
        if o and n['filePath'] in fresh and o.get('lineRange') == n.get('lineRange'):
            n['summary'] = o['summary']
            kept += 1
    # узлы и связи, которых нет в детерминированной сборке (файлы вне извлекателя структуры)
    for n in ov['nodes']:
        if n['id'] not in ids and n['filePath'] in fresh:
            kg['nodes'].append(n)
            ids.add(n['id'])
    have = {(e['source'], e['target'], e['type']) for e in kg['edges']}
    extra = [e for e in ov['edges'] if (e['source'], e['target'], e['type']) not in have
             and e['source'] in ids and e['target'] in ids]
    kg['edges'] += extra
    file_ids = {n['id'] for n in kg['nodes'] if n['type'] not in ('function', 'class')}
    placed = set()
    layers = []
    for lay in ov['layers']:
        lay = dict(lay, nodeIds=[i for i in lay['nodeIds'] if i in file_ids])
        lay['containerLabels'] = [dict(c, nodeIds=[i for i in c['nodeIds'] if i in file_ids])
                                  for c in lay.get('containerLabels', [])]
        lay['containerLabels'] = [c for c in lay['containerLabels'] if c['nodeIds']]
        placed |= set(lay['nodeIds'])
        layers.append(lay)
    base_layer = {i: l['id'] for l in kg['layers'] for i in l['nodeIds']}
    by_id = {l['id']: l for l in layers}
    for i in sorted(file_ids - placed):  # новые файлы — в слой по правилу сборки
        if base_layer.get(i) in by_id:
            by_id[base_layer[i]]['nodeIds'].append(i)
    kg['layers'] = [l for l in layers if l['nodeIds']]
    kg['tour'] = [dict(t, nodeIds=[i for i in t['nodeIds'] if i in ids]) for t in ov['tour']]
    dump(UA / 'knowledge-graph.json', kg)

    report = {'summaries': kept, 'extraEdges': len(extra), 'staleFiles': stale}
    dom = OV / 'domain-graph.json'
    if dom.exists():
        d = load(dom)
        bad = [n['id'] for n in d['nodes'] if n['type'] == 'step'
               and (n['filePath'] not in fresh)]
        if bad:
            report['domainGraph'] = f'оставлена базовая карта: {len(bad)} шагов в изменённых файлах'
        else:
            d['project'] = kg['project']
            dump(UA / 'domain-graph.json', d)
            report['domainGraph'] = 'восстановлена расширенная карта'
    lessons = OV / 'code-lessons.json'
    if lessons.exists():
        cl = load(lessons)
        files = {n['filePath']: n for n in kg['nodes'] if n['type'] not in ('function', 'class')}
        out = {}
        for f, n in files.items():
            les = cl['files'].get(f)
            out[f] = les if les and f in fresh else {'overview': n['summary'], 'sections': []}
        cl['files'] = out
        dump(UA / 'code-lessons.json', cl)
    print('Смысловой слой:', json.dumps(report, ensure_ascii=False))
    if stale:
        print(f'Разметить заново {len(stale)} изменившихся файлов, затем выполнить '
              '`python3 scripts/sdd/overlay.py save`', file=sys.stderr)


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('action', choices=['save', 'apply', 'restore-graphify'])
    {'save': save, 'apply': apply, 'restore-graphify': restore_graphify}[ap.parse_args().action]()
