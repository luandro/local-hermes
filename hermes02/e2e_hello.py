"""End-to-end HERMES-02 test as hermes-dispatch: propose->approve->dispatch->rootless Docker.
Uses a HARMLESS image (hello-world) via the real DockerExecutor. Proves the capability path."""
import os, tempfile
from pathlib import Path
from hermes02.broker import Broker, Provenance
from hermes02.registrar import Registrar
from hermes02.dispatcher import Dispatcher
from hermes02.docker_executor import DockerExecutor

d = Path(tempfile.mkdtemp())
b = Broker(d/"broker.json", owner_id="424242", chat_id="424242")
r = Registrar(d/"audit"/"audit.json")
ex = DockerExecutor()
disp = Dispatcher(b, r, ex)
prov = Provenance("424242","424242","999","default","e2e",fresh_native=True,update_ref="e2e-1")

# harmless manifest: hello-world, no ports/mounts, rootless
def resolve(kind, slug):
    return {"version":1,"image":"hello-world:latest","ports":[],"mounts":[],
            "network":"bridge","user":"1000","capabilities":[],"security":[],
            "entrypoint":"","env_refs":[],"replace":{"existing_id":None},"target":"local"}
def render(pa): return f"plano {pa.frozen.slug} id={pa.action_id}"

pa = b.propose({"kind":"selfhost-install","params":{"slug":"hello-world"}}, resolve, render)
print("proposed:", pa.action_id, "hash", pa.frozen.action_hash[:12])
b.approve(pa.action_id, prov)
res = disp.dispatch(pa.action_id, pa.frozen.action_hash, prov)
print("dispatch:", res.status, res.detail)
# idempotent replay -> rejected
res2 = disp.dispatch(pa.action_id, pa.frozen.action_hash, prov)
print("replay:", res2.status)
print("chain_ok:", r.verify_chain())
