"""Fixed first-order Python mutations. No test or model input."""
import ast
import json
import hashlib
import sys
from pathlib import Path

projects = {
    "tinydb": ("msiemens-tinydb-10644a0", "tinydb/table.py", {
        "Table": "search update upsert remove truncate clear_cache _update_table".split()}),
    "cachetools": ("tkem-cachetools-d6957d8", "src/cachetools/__init__.py", {
        "Cache": "__setitem__ __delitem__ get pop setdefault".split(),
        "LRUCache": "__getitem__ __setitem__ __delitem__ popitem __touch".split()})
}

def sha(data):
    return hashlib.sha256(data).hexdigest()

def enumerate_edits(source, methods):
    lines = source.splitlines(keepends=True)
    for cls in ast.parse(source).body:
        if not isinstance(cls, ast.ClassDef) or cls.name not in methods:
            continue
        for method in cls.body:
            if not isinstance(method, ast.FunctionDef) or method.name not in methods[cls.name]:
                continue
            for n in ast.walk(method):
                if isinstance(n, ast.If):
                    n = n.test
                    op = "negate"
                elif isinstance(n, ast.Expr) and isinstance(n.value, ast.Call):
                    op = "omit-call"
                elif isinstance(n, (ast.Delete, ast.AugAssign)) or (
                    isinstance(n, ast.Assign) and isinstance(n.targets[0], (ast.Subscript, ast.Attribute))):
                    op = "omit-write"
                elif isinstance(n, ast.Compare) and len(n.ops) == 1 and isinstance(n.ops[0], (ast.Lt, ast.Gt)):
                    op = "inclusive"
                elif isinstance(n, ast.Return) and n.value is not None and not isinstance(n.value, ast.Constant):
                    op = "return-none"
                else:
                    continue
                if n.lineno != n.end_lineno:
                    continue
                old = lines[n.lineno-1][n.col_offset:n.end_col_offset]
                new = {"negate":f"not ({old})", "inclusive":old.replace("<", "<=").replace(">", ">="),
                       "return-none":"return None"}.get(op,"pass")
                if op == "omit-call" and old=="self.popitem()":
                    # This is the only statement of an eviction while loop. Never remove its progress.
                    continue
                yield dict(symbol=f"{cls.name}.{method.name}",line=n.lineno,col=n.col_offset,op=op,old=old,new=new)

def amend(source, edit):
    parts=source.splitlines(keepends=True)
    i,j=edit['line']-1,edit['col']
    end=j+len(edit['old'])
    assert parts[i][j:end]==edit['old']
    parts[i]=parts[i][:j]+edit['new']+parts[i][end:]
    return ''.join(parts)

def build(root):
    doc={}
    for key,(folder,path,methods) in projects.items():
        src=(root/folder/path).read_text()
        changes=sorted(enumerate_edits(src,methods),key=lambda x:(x['line'],x['col'],x['op']))
        for i,change in enumerate(changes,1):
            updated=amend(src,change)
            compile(updated,path,"exec")
            change.update(id=key[0]+str(i).zfill(2),sha=sha(updated.encode()))
        assert len({x['sha'] for x in changes})==len(changes)
        doc[key]=dict(source=sha(src.encode()),edits=changes)
    return doc

if __name__=='__main__':
    print(json.dumps(build(Path(sys.argv[1])),indent=2))
