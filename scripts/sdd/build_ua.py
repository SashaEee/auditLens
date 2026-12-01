"""Сборка knowledge-graph.json Understand-Anything из детерминированных выходов его скриптов.
Структура (файлы, функции, классы, импорты, вызовы внутри файла) — из extract-structure /
extract-import-map. Смысловая часть (summary файла) — из докстринга модуля, без LLM."""
import ast, json, os, subprocess, collections, datetime
ROOT = os.getcwd(); I = '.ua/intermediate'
st = json.load(open(f'{I}/structure.json'))['results']
im = json.load(open(f'{I}/import-map.json'))['importMap']
git = subprocess.run(['git','rev-parse','HEAD'],capture_output=True,text=True).stdout.strip()

LAYERS = {
 'web': ('Веб-слой и API', 'FastAPI-приложение, эндпоинты, SSE, выгрузки, почта, «Пульс», SPA-статика'),
 'ai': ('ИИ-помощник: быстрый ответ', 'Роутер глубины, Hermes/MCP, analyst, тиринг моделей'),
 'research': ('ИИ-помощник: отчёт (deep research)', 'gpt-researcher-движок (gptr/), Conductor v2, legacy EAV-конвейер'),
 'rag': ('RAG, поиск и «Аудит отзывов»', 'Веб-поиск, fetch/парсеры, индексатор, эмбеддинги, аналитика отзывов'),
 'digest': ('«Новостные обзоры»', 'Ежедневный брифинг, поток новостей, «Для вас», мероприятия'),
 'loophole': ('«Аудит уязвимостей» (Лазейки)', 'nanobot-агент, парсеры, БЗ, RBAC, маскировка ПД'),
 'vsp': ('«Аудит сети ВСП»', 'Сборщик отзывов о ВСП, справочник, ночные сигналы, своя БД'),
 'ingest': ('Сбор и нормализация рынка', 'Адаптеры источников, раннер ingest, нормализация офферов SCD2, качество'),
 'core': ('Ядро', 'Конфиг, сессии БД, модели обмена, хеши, якорь даты, направления, категории'),
 'infra': ('Инфраструктура и данные', 'Миграции, конфиги, Docker, скрипты, деплой'),
}
def layer_of(p):
    if not p.startswith('src/bank_audit/'): return 'infra'
    sub = p[len('src/bank_audit/'):].split('/')[0]
    if sub in ('web','ai','research','rag','digest','loophole','vsp'): return sub
    if sub in ('sources','collectors','normalizer','orchestrator','quality','storage','notifier','analytics'): return 'ingest'
    return 'core'

def docsum(p):
    if not p.endswith('.py'): return ''
    try: d = ast.get_docstring(ast.parse(open(p, encoding='utf-8').read())) or ''
    except Exception: return ''
    return ' '.join(d.strip().split('\n\n')[0].split())[:400]

def complexity(n):
    return 'simple' if n < 150 else 'moderate' if n < 600 else 'complex'

nodes, edges, seen = [], [], set()
def add(n):
    if n['id'] in seen: return
    seen.add(n['id']); nodes.append(n)
TYPE = {'code':'file','script':'file','config':'config','docs':'document','infra':'resource','data':'schema','markup':'file'}
byfile = {}
for r in st:
    p = r['path']; lay = layer_of(p); byfile[p] = r
    s = docsum(p) or f"{r['language']}-файл слоя «{LAYERS[lay][0]}», {r['totalLines']} строк."
    add({'id': f'file:{p}', 'type': TYPE.get(r['fileCategory'],'file'), 'name': os.path.basename(p),
         'filePath': p, 'summary': s, 'tags': [lay, r['fileCategory'], r['language']],
         'complexity': complexity(r['totalLines'])})
    for fn in r.get('functions', []):
        fid = f"function:{p}:{fn['name']}"
        add({'id': fid, 'type':'function','name':fn['name'],'filePath':p,
             'lineRange':[fn['startLine'],fn['endLine']],'summary':f"Функция {fn['name']}({', '.join(fn.get('params',[]))[:120]}) в {os.path.basename(p)}.",
             'tags':[lay,'function'],'complexity':complexity(fn['endLine']-fn['startLine'])})
        edges.append({'source':f'file:{p}','target':fid,'type':'contains','direction':'forward','weight':1.0})
    for c in r.get('classes', []):
        cid = f"class:{p}:{c['name']}"
        add({'id': cid, 'type':'class','name':c['name'],'filePath':p,
             'lineRange':[c['startLine'],c['endLine']],'summary':f"Класс {c['name']} в {os.path.basename(p)}; методы: {', '.join(c['methods'][:8]) or '—'}.",
             'tags':[lay,'class'],'complexity':complexity(c['endLine']-c['startLine'])})
        edges.append({'source':f'file:{p}','target':cid,'type':'contains','direction':'forward','weight':1.0})
    # вызовы внутри файла (имена разрешаются однозначно)
    local = {fn['name'] for fn in r.get('functions', [])}
    ek = set()
    for c in r.get('callGraph', []):
        a, b = c['caller'], c['callee']
        if a in local and b in local and a != b and (a,b) not in ek:
            ek.add((a,b)); edges.append({'source':f'function:{p}:{a}','target':f'function:{p}:{b}','type':'calls','direction':'forward','weight':0.8})
for a, bs in im.items():
    for b in bs:
        if f'file:{a}' in seen and f'file:{b}' in seen and a != b:
            edges.append({'source':f'file:{a}','target':f'file:{b}','type':'imports','direction':'forward','weight':0.7})
# миграции → документирует схему
layers = []
for k,(name,desc) in LAYERS.items():
    ids = [n['id'] for n in nodes if n['type'] != 'function' and n['type'] != 'class' and layer_of(n['filePath']) == k]
    if ids: layers.append({'id': f'layer:{k}', 'name': name, 'description': desc, 'nodeIds': ids})
tour_files = [
 ('Вход: CLI и веб-приложение', ['src/bank_audit/cli.py','src/bank_audit/web/app.py'], 'Все HTTP/SSE-эндпоинты и фоновые циклы стартуют в web/app.py (lifespan).'),
 ('Ядро: конфиг и БД', ['src/bank_audit/config.py','src/bank_audit/db.py'], 'Единая точка сессий БД — db.session(); самые нагруженные зависимости проекта.'),
 ('Модели и тиринг', ['src/bank_audit/ai/llm_utils.py','src/bank_audit/ai/analyst.py'], 'Все LLM-вызовы идут через тиры моделей.'),
 ('ИИ-помощник: отчёт', ['src/bank_audit/ai/router.py','src/bank_audit/research/gptr/stream.py','src/bank_audit/research/gptr/facts.py','src/bank_audit/research/gptr/critic.py'], 'Факты → критик → писатель: числа только из фактов.'),
 ('Аудит отзывов', ['src/bank_audit/rag/reviews_dash.py','src/bank_audit/rag/review_annotate.py','src/bank_audit/rag/review_stats.py'], 'Риск-радар жалоб и разметка по кодификатору.'),
 ('Новостные обзоры', ['src/bank_audit/digest/scheduler.py','src/bank_audit/digest/aggregator.py','src/bank_audit/digest/writer.py'], 'SQL-секции без LLM + 3 LLM-вызова в сутки.'),
 ('Аудит уязвимостей', ['src/bank_audit/loophole/web.py','src/bank_audit/loophole/chat/graph.py','src/bank_audit/loophole/repository.py'], 'nanobot-агент, RBAC и маскировка ПД.'),
 ('Аудит сети ВСП', ['src/bank_audit/vsp/mass.py','src/bank_audit/vsp/signals/run.py','src/bank_audit/web/vsp_api.py'], 'Отдельная БД, ночной расчёт сигналов, API только на чтение.'),
]
tour = [{'order':i+1,'title':t,'description':d,'nodeIds':[f'file:{f}' for f in fs if f'file:{f}' in seen]} for i,(t,fs,d) in enumerate(tour_files)]
kg = {'version':'1.0.0','kind':'codebase','project':{'name':'AuditLens','languages':sorted({r['language'] for r in st if r['language'] not in ('unknown',)}),
      'frameworks':['FastAPI','SQLAlchemy 2','PostgreSQL + pgvector','React 18 (без сборки)','gpt-researcher','nanobot-ai','Playwright'],
      'description':'Deep-Research платформа для внутреннего аудита банковских продуктов.','analyzedAt':datetime.datetime.now(datetime.timezone.utc).isoformat(),'gitCommitHash':git},
      'nodes':nodes,'edges':edges,'layers':layers,'tour':tour}
json.dump(kg, open('.ua/knowledge-graph.json','w'), ensure_ascii=False, indent=1)
json.dump({'lastAnalyzedAt':kg['project']['analyzedAt'],'gitCommitHash':git,'version':'1.0.0','analyzedFiles':len(st)}, open('.ua/meta.json','w'))
print(len(nodes), len(edges), collections.Counter(n['type'] for n in nodes), collections.Counter(e['type'] for e in edges))
