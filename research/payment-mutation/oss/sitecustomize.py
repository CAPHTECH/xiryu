"""Process-local import and line evidence for Python 3.12."""
import os
import sys
import hashlib

if os.getenv("XR_TARGET"):
    path=os.environ["XR_TARGET"]
    line=int(os.environ["XR_LINE"])
    log=os.environ["XR_TRACE"]
    m=sys.monitoring
    def hit(code,n):
        if code.co_filename==path:
            if n==line:
                with open(log,"a") as f: print("hit",os.getpid(),n,file=f)
            if code.co_name=="<module>" and code.co_firstlineno==1 and not getattr(hit,"seen",False):
                hit.seen=True
                with open(path,"rb") as f: digest=hashlib.sha256(f.read()).hexdigest()
                with open(log,"a") as f: print("loaded",os.getpid(),digest,file=f)
        return m.DISABLE
    m.use_tool_id(4,"xr2")
    m.register_callback(4,m.events.LINE,hit)
    m.set_events(4,m.events.LINE)
