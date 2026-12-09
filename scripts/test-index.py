# Lista o que os testes especificam: só as descrições, por arquivo e seção, sem o código.
# Uso (da raiz): bun run test:index [arquivo ou pasta...]   (padrão: apps/*/test)
import ast
import re
import sys
from pathlib import Path

SECTION_PY = re.compile(r'^# --- (.+?) -*$')
CALL_TS = re.compile(r"^\s*(describe|test|test\.todo|test\.skip|it)\(\s*(['\"`])(.+?)\2")


def python_items(source: str):
    sections = {n: m[1] for n, line in enumerate(source.splitlines(), 1) if (m := SECTION_PY.match(line))}
    for node in ast.parse(source).body:
        if not (isinstance(node, ast.FunctionDef) and node.name.startswith('test_')):
            continue
        yield from (('section', sections.pop(n)) for n in sorted(sections) if n < node.lineno)
        skip = next((d for d in node.decorator_list if 'skip' in ast.unparse(d)), None)
        text = ast.get_docstring(node) or f'(sem descrição: {node.name})'
        yield ('todo' if skip else 'test', text + (f' — {ast.unparse(skip)}' if skip else ''))


def ts_items(source: str):
    for line in source.splitlines():
        if m := CALL_TS.match(line):
            kind = {'describe': 'section', 'test.todo': 'todo', 'test.skip': 'todo'}.get(m[1], 'test')
            yield (kind, m[3])


def main(args: list[str]) -> None:
    roots = [Path(a) for a in args] or sorted(Path('apps').glob('*/test'))
    files = [f for r in roots for f in ([r] if r.is_file() else sorted(r.rglob('*')))
             if f.name.startswith('test_') and f.suffix == '.py' or f.name.endswith('.spec.ts')]
    for path in files:
        source = path.read_text()
        print(f'\n{path}')
        for kind, text in (python_items if path.suffix == '.py' else ts_items)(source):
            print({'section': f'  {text}', 'test': f'    - {text}', 'todo': f'    [em aberto] {text}'}[kind])


main(sys.argv[1:])
