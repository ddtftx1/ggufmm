import importlib.machinery, importlib.util, sys
from pathlib import Path
loader=importlib.machinery.SourceFileLoader('lm',str(Path(__file__).resolve().parent.parent/'tools'/'lmarun'))
spec=importlib.util.spec_from_loader('lm',loader)
m=importlib.util.module_from_spec(spec); sys.modules['lm']=m
loader.exec_module(m)
BIN=Path('/fake/llama-cli'); SRV=Path('/fake/llama-server'); GP=Path('/fake/m.gguf')
fail=[]
ok_names=[]
def ck(n,c,extra=''):
    print(('  OK  ' if c else '  FAIL')+' '+n+(('  '+extra) if not c else ''))
    if c: ok_names.append(n)
    else: fail.append(n)

c=m.ModelConf()
ck('默认 ctx<=2048', c.ctx<=2048, str(c.ctx))
ck('默认 predict<=256', c.predict<=256, str(c.predict))
ck('默认 threads<=4', c.threads<=4, str(c.threads))

a=m.compose_args(BIN,GP,c)
ck('默认 -t 4', '-t' in a and a[a.index('-t')+1]=='4', str(a))
ck('默认 -c 2048', '-c' in a and a[a.index('-c')+1]=='2048')
ck('默认 -n 256', '-n' in a and a[a.index('-n')+1]=='256')
ck('默认无 -p', '-p' not in a)

bad=m.ModelConf(ctx=32768,predict=-1,threads=16)
b=m.compose_args(BIN,GP,bad)
ck('16核被夹到4', '-t' in b and b[b.index('-t')+1]=='4', str(b))
ck('predict=-1 不传 -n', '-n' not in b, str(b))

c2=m.ModelConf(first_prompt='你好呀')
e=m.compose_args(BIN,GP,c2)
ck('首句不进 argv', '你好呀' not in ' '.join(e))

s=m.compose_args(SRV,GP,c,True,9090)
ck('server 有 --port', '--port' in s and s[s.index('--port')+1]=='9090', str(s))
ck('server 无 -n', '-n' not in s)

c3=m.ModelConf(extra='--top-k 40')
f=m.compose_args(BIN,GP,c3)
ck('extra 透传', '--top-k' in f and f[f.index('--top-k')+1]=='40', str(f))

ck('线程候选 max<=4', max(m.THREAD_STEPS)<=4, str(m.THREAD_STEPS))
ck('ctx 候选 max<=8192', max(m.CTX_STEPS)<=8192, str(m.CTX_STEPS))

print()
print('='*50)
print('%d passed, %d failed' % (len(ok_names), len(fail)))
sys.exit(1 if fail else 0)
