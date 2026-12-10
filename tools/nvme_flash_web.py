#!/usr/bin/env python3
"""
nvme_flash_web.py - browser-based GUI for nvme_rootfs.py (Python standard library only).

Runs as root on http://127.0.0.1:8765 inside the live session; the desktop opens it in the
default browser on login. No Tk / GTK / extra packages needed - only python3 and a browser,
both present on every desktop live ISO.

Safety:
  * binds to 127.0.0.1 only
  * every request must carry the Host of this server (blocks DNS-rebinding)
  * /api/* needs the per-run token, which is only embedded in the page served at "/"
    (a foreign web page cannot read it - same-origin policy)
  * a real wipe needs the disk name typed back; the server re-checks it and refuses the
    disk holding the live medium
"""

import argparse
import json
import os
import platform
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import nvme_flash_core as core  # noqa: E402

TOKEN = secrets.token_urlsafe(24)
PORT = 8765
REQUIRED_TOOLS = ("parted", "mkfs.vfat", "mkfs.ext4", "grub-install", "blkid", "wipefs", "lsblk")
OPTIONAL_TOOLS = ("cpio", "pigz", "sgdisk", "efibootmgr")


# =============================================================================
# Job (one flash at a time)
# =============================================================================
class Job:
    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.lines = []
        self.running = False
        self.rc = None
        self.pct = 0
        self.stage = "待命"
        self.t0 = 0.0
        self.t1 = 0.0
        self.proc = None
        self.error = ""
        self.dry = False
        self.stages = core.STAGES_DISK

    def add(self, text):
        with self.lock:
            self.lines.append(text.rstrip("\n"))
            if text.startswith("==> "):
                for key, pct, label in self.stages:
                    if key in text and pct >= self.pct:
                        self.pct, self.stage = pct, label
                        break

    def snapshot(self, start):
        with self.lock:
            end = self.t1 if (not self.running and self.t1) else time.time()
            return {
                "lines": self.lines[start:], "next": len(self.lines), "running": self.running,
                "rc": self.rc, "pct": self.pct, "stage": self.stage, "error": self.error,
                "elapsed": int(end - self.t0) if self.t0 else 0, "dry": self.dry,
            }


JOB = Job()
BACKEND = core.find_backend()
BACKEND_MOD = core.load_backend(BACKEND)


def run_job(opts, dry, verify):
    try:
        if verify and not dry:
            JOB.add("==> 驗證 rootfs gzip 完整性\n")
            tool = "pigz" if shutil.which("pigz") else "gzip"
            rc = subprocess.run([tool, "-t", opts["rootfs"]], stdin=subprocess.DEVNULL).returncode
            if rc != 0:
                JOB.error = "rootfs 檔案損毀（gzip -t 失敗），已中止，磁碟未被修改。"
                JOB.add("ERROR: " + JOB.error + "\n")
                JOB.rc = 1
                return
            JOB.pct = 2
        cmd = core.build_command(BACKEND, opts, dry)
        JOB.add("$ " + " ".join(cmd) + "\n")
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, bufsize=1)
        JOB.proc = proc
        for line in proc.stdout:
            JOB.add(line)
        JOB.rc = proc.wait()
        if JOB.rc == 0:
            JOB.pct, JOB.stage = 100, ("預演完成" if dry else "完成")
        else:
            JOB.stage = "失敗"
    except Exception as e:                                   # never die silently
        JOB.error = "內部錯誤：%s" % e
        JOB.add("ERROR: " + JOB.error + "\n")
        JOB.rc = 1
    finally:
        JOB.t1 = time.time()
        JOB.proc = None
        JOB.running = False


# =============================================================================
# State
# =============================================================================
def env_check():
    missing = [t for t in REQUIRED_TOOLS if not shutil.which(t)]
    optional = [t for t in OPTIONAL_TOOLS if not shutil.which(t)]
    mods = {a: os.path.isfile("/usr/lib/grub/%s-efi/modinfo.sh" % a) for a in ("x86_64", "arm64")}
    return {"missing": missing, "optional_missing": optional, "grub_modules": mods,
            "host_arch": platform.machine()}


def disk_json(d):
    return {"path": d.path, "name": d.name, "size": d.size, "size_h": core.human(d.size),
            "model": d.model, "serial": d.serial, "tran": d.tran, "live": d.live_medium,
            "mounts": d.mountpoints(), "parts": d.partition_text(), "nvme": d.is_nvme()}


def state(show_all, rescan):
    extra = core.mount_payload_partitions() if rescan else []
    rootfs, kernels = core.scan_payload(extra)
    disks = core.list_disks(show_all)
    return {
        "disks": [disk_json(d) for d in disks],
        "rootfs": [{"path": p, "label": l} for p, l in rootfs],
        "kernels": [{"path": p, "label": l, "arch": core.detect_arch(BACKEND_MOD, p)} for p, l in kernels],
        "env": env_check(),
        "backend": bool(BACKEND),
        "running": JOB.running,
    }


def check_start(body):
    """-> (opts, dry, verify, error)"""
    dry = bool(body.get("dry_run"))
    opts = {
        "device": str(body.get("device", "")),
        "mode": body.get("mode", "ram"),
        "boot_name": str(body.get("boot_name", "")).strip(),
        "rootfs": str(body.get("rootfs", "")),
        "kernel": str(body.get("kernel", "")),
        "arch": body.get("arch", "auto"),
        "esp_size": str(body.get("esp_size", "")).strip(),
        "serial": str(body.get("serial", "")).strip(),
        "cmdline": str(body.get("cmdline", "")).strip(),
    }
    if opts["mode"] not in ("ram", "disk"):
        return opts, dry, False, "模式錯誤。"
    err = core.validate(opts)
    if err:
        return opts, dry, False, err
    disks = {d.path: d for d in core.list_disks(True)}
    disk = disks.get(opts["device"])
    if not disk:
        return opts, dry, False, "找不到磁碟 %s（請重新整理）。" % opts["device"]
    if disk.live_medium:
        return opts, dry, False, "%s 是目前的開機媒體，不能作為燒錄目標。" % disk.path
    if not dry and str(body.get("confirm", "")).strip() != disk.name:
        return opts, dry, False, "確認字串不符，請輸入磁碟名稱 %s。" % disk.name
    return opts, dry, bool(body.get("verify", True)), ""


# =============================================================================
# HTTP
# =============================================================================
class Handler(BaseHTTPRequestHandler):
    server_version = "nvme-flash"

    def log_message(self, fmt, *args):                        # keep journal quiet
        pass

    # ---- helpers ----------------------------------------------------------
    def host_ok(self):
        host = (self.headers.get("Host") or "").lower()
        return host in ("127.0.0.1:%d" % PORT, "localhost:%d" % PORT)

    def send_json(self, obj, code=200):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def deny(self, code=403, msg="forbidden"):
        self.send_json({"error": msg}, code)

    def api_ok(self):
        return self.host_ok() and secrets.compare_digest(self.headers.get("X-Token", ""), TOKEN)

    def read_body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}") if 0 < n < 1_000_000 else {}
        except ValueError:
            return {}

    # ---- routes -----------------------------------------------------------
    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(url.query)
        if not self.host_ok():
            return self.deny()
        if url.path == "/":
            page = PAGE.replace("__TOKEN__", TOKEN).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            self.wfile.write(page)
            return
        if not self.api_ok():
            return self.deny()
        if url.path == "/api/state":
            return self.send_json(state(q.get("all", ["0"])[0] == "1", q.get("rescan", ["0"])[0] == "1"))
        if url.path == "/api/log":
            try:
                start = max(0, int(q.get("from", ["0"])[0]))
            except ValueError:
                start = 0
            return self.send_json(JOB.snapshot(start))
        self.deny(404, "not found")

    def do_POST(self):
        if not self.api_ok():
            return self.deny()
        path = urllib.parse.urlparse(self.path).path
        body = self.read_body()
        if path == "/api/start":
            if not BACKEND:
                return self.send_json({"error": "找不到 nvme_rootfs.py"}, 500)
            with JOB.lock:
                if JOB.running:
                    return self.send_json({"error": "已有作業進行中。"}, 409)
            opts, dry, verify, err = check_start(body)
            if err:
                return self.send_json({"error": err}, 400)
            with JOB.lock:
                if JOB.running:
                    return self.send_json({"error": "已有作業進行中。"}, 409)
                JOB.reset()
                JOB.running, JOB.dry, JOB.t0 = True, dry, time.time()
                JOB.stages = core.STAGES_RAM if opts["mode"] == "ram" else core.STAGES_DISK
            threading.Thread(target=run_job, args=(opts, dry, verify), daemon=True).start()
            return self.send_json({"ok": True})
        if path == "/api/cancel":
            proc = JOB.proc
            if proc:
                proc.send_signal(signal.SIGINT)               # backend cleans up its mounts on SIGINT
            return self.send_json({"ok": bool(proc)})
        if path == "/api/power":
            if JOB.running:
                return self.send_json({"error": "作業進行中。"}, 409)
            action = body.get("action")
            if action not in ("reboot", "poweroff"):
                return self.send_json({"error": "bad action"}, 400)
            subprocess.Popen(["systemctl", action])
            return self.send_json({"ok": True})
        self.deny(404, "not found")


def make_server(port=PORT, host="127.0.0.1"):
    global PORT
    PORT = port
    return ThreadingHTTPServer((host, port), Handler)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args()
    if os.geteuid() != 0:
        print("WARNING: not root - flashing will fail (sudo python3 %s)" % sys.argv[0], file=sys.stderr)
    srv = make_server(args.port)
    print("NVMe flash UI on http://127.0.0.1:%d/" % args.port, flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


# =============================================================================
# Page (single file, no external assets)
# =============================================================================
PAGE = r"""<!doctype html>
<html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>NVMe Rootfs 燒錄工具</title>
<style>
:root{--bg:#f3f4f6;--card:#fff;--fg:#1f2933;--mut:#616e7c;--line:#d5dae0;--acc:#0b6bcb;--bad:#c0392b;--ok:#1e8449;--warn:#a05000}
@media(prefers-color-scheme:dark){:root{--bg:#161b22;--card:#1f262f;--fg:#e6edf3;--mut:#9aa7b4;--line:#33404d;--acc:#4da3ff;--bad:#ff7b6b;--ok:#5fd18a;--warn:#e0a458}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,"Noto Sans CJK TC","Noto Sans TC",sans-serif}
main{max-width:980px;margin:0 auto;padding:16px}
h1{font-size:22px;margin:4px 0 12px}
section{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px;margin:12px 0}
h2{font-size:15px;margin:0 0 8px}
table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line)}
tr.disk{cursor:pointer}tr.disk:hover{background:rgba(127,127,127,.1)}tr.sel{background:rgba(11,107,203,.15)}tr.off{opacity:.45;cursor:not-allowed}
select,input[type=text]{width:100%;padding:7px;border:1px solid var(--line);border-radius:6px;background:var(--card);color:var(--fg);font:inherit}
label{display:block;margin:4px 0}.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}.row>*{flex:1}
.grid{display:grid;grid-template-columns:90px 1fr;gap:8px 10px;align-items:center}
button{padding:9px 16px;border:1px solid var(--line);border-radius:7px;background:var(--card);color:var(--fg);font:inherit;cursor:pointer}
button.go{background:var(--acc);border-color:var(--acc);color:#fff;font-weight:600}button:disabled{opacity:.45;cursor:not-allowed}
.note{color:var(--warn);font-size:13px;margin:6px 0}.mut{color:var(--mut);font-size:13px}.bad{color:var(--bad)}.ok{color:var(--ok)}
pre{background:#0f1418;color:#d8e0e8;padding:10px;border-radius:8px;height:230px;overflow:auto;margin:8px 0 0;font:12.5px/1.45 ui-monospace,Menlo,Consolas,monospace;white-space:pre-wrap}
.bar{height:14px;background:var(--line);border-radius:8px;overflow:hidden}.bar>div{height:100%;width:0;background:var(--acc);transition:width .4s}
dialog{border:1px solid var(--line);border-radius:12px;background:var(--card);color:var(--fg);max-width:560px;width:92%}
dialog::backdrop{background:rgba(0,0,0,.55)}.parts{white-space:pre;font:12.5px ui-monospace,monospace;background:rgba(127,127,127,.12);padding:8px;border-radius:6px;max-height:140px;overflow:auto}
.bottom{display:flex;gap:10px;flex-wrap:wrap}.sp{margin-left:auto}
</style></head><body><main>
<h1>NVMe Rootfs 燒錄工具</h1>
<div id="envwarn" class="note" style="display:none"></div>

<section><h2>1. 選擇目標 NVMe 硬碟（整顆會被清除）</h2>
 <table><thead><tr><th></th><th>裝置</th><th>容量</th><th>型號</th><th>序號</th><th>狀態</th></tr></thead><tbody id="disks"></tbody></table>
 <div class="row" style="margin-top:8px"><label style="flex:0"><input type="checkbox" id="all"> 顯示所有磁碟（含 SATA / USB）</label><span></span><button id="refresh" style="flex:0;white-space:nowrap">重新整理</button></div>
 <div class="parts" id="parts" style="margin-top:8px">（請選擇一顆磁碟）</div>
</section>

<section><h2>2. 選擇要燒錄的 rootfs 與 vmlinuz</h2>
 <div class="grid"><span>rootfs</span><select id="rootfs"></select><span>vmlinuz</span><select id="kernel"></select></div>
 <div class="mut" id="payloadnote" style="margin-top:6px"></div>
</section>

<section><h2>3. 燒錄模式</h2>
 <label><input type="radio" name="mode" value="ram"> <b>RAM 開機</b>：vmlinuz + cpio.gz 放進 ESP，GRUB 當 initramfs 載入（重開機變更消失，剩餘空間為 data 分割區）</label>
 <label><input type="radio" name="mode" value="disk"> <b>磁碟安裝</b>：rootfs 解開到 ext4，一般 OS 方式開機（資料保留，建議用 .tar.gz）</label>
 <div class="note" id="modenote"></div>
 <div class="row"><label style="flex:0;white-space:nowrap">開機名稱</label><input type="text" id="bootname" value="ubuntu" style="max-width:200px;flex:0">
  <label style="flex:0;white-space:nowrap"><input type="checkbox" id="verify" checked> 燒錄前驗證 gzip 完整性</label></div>
 <details style="margin-top:8px"><summary>進階選項</summary>
  <div class="grid" style="margin-top:8px"><span>目標架構</span><select id="arch"><option value="auto">自動（依 kernel）</option><option value="x86_64">x86_64</option><option value="arm64">arm64</option></select>
  <span>ESP 大小</span><input type="text" id="esp" placeholder="留空 = 自動（磁碟 1GiB / RAM 8GiB）">
  <span>序列埠</span><input type="text" id="serial" value="auto" placeholder="auto / none / ttyS0,115200">
  <span>kernel 參數</span><input type="text" id="cmdline" placeholder="額外 kernel 參數"></div></details>
</section>

<section><h2>4. 進度</h2>
 <div class="row"><span id="stage">待命</span><span id="elapsed" style="text-align:right"></span></div>
 <div class="bar"><div id="fill"></div></div><pre id="log"></pre>
</section>

<div class="bottom">
 <button id="dry">預演（不寫入）</button><button id="go" class="go">開始燒錄</button><button id="cancel" disabled>中止</button>
 <span class="sp"></span><button id="reboot">重新啟動</button><button id="poweroff">關機</button>
</div>

<dialog id="dlg"><h2 style="margin-top:0">確認清除並燒錄</h2>
 <div id="dtext"></div><div class="parts" id="dparts" style="margin:8px 0"></div>
 <p>此動作無法復原。若確定，請輸入 <b id="dname"></b> 後按確認。</p>
 <input type="text" id="dconfirm" autocomplete="off">
 <div class="bottom" style="margin-top:12px"><button id="dok" class="go" disabled>確認燒錄</button><button id="dcancel">取消</button></div>
</dialog>

<script>
const T="__TOKEN__";let S={disks:[],rootfs:[],kernels:[]},sel=null,logPos=0,timer=null;
const $=id=>document.getElementById(id);
async function api(path,body){const o=body===undefined?{headers:{"X-Token":T}}:{method:"POST",headers:{"X-Token":T,"Content-Type":"application/json"},body:JSON.stringify(body)};
 const r=await fetch(path,o);const j=await r.json().catch(()=>({error:"回應格式錯誤"}));if(!r.ok)throw new Error(j.error||r.statusText);return j}
const esc=s=>String(s).replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const base=p=>p.split("/").pop();

function drawDisks(){const tb=$("disks");tb.innerHTML="";
 if(!S.disks.length){tb.innerHTML='<tr><td colspan="6" class="mut">找不到可用的磁碟。</td></tr>';return}
 S.disks.forEach(d=>{const tr=document.createElement("tr");
  const state=d.live?"目前開機媒體（禁止）":(d.mounts.length?"有掛載："+d.mounts.slice(0,2).join(","):"可用");
  tr.className="disk"+(d.live?" off":"")+(sel&&sel.path===d.path?" sel":"");
  tr.innerHTML=`<td><input type="radio" ${sel&&sel.path===d.path?"checked":""} ${d.live?"disabled":""}></td><td>${esc(d.path)}</td><td>${esc(d.size_h)}</td><td>${esc(d.model)}</td><td>${esc(d.serial)}</td><td class="${d.live?"bad":""}">${esc(state)}</td>`;
  if(!d.live)tr.onclick=()=>{sel=d;drawDisks();$("parts").textContent="現有內容（將被清除）：\n"+d.parts};tb.appendChild(tr)})}

function fill(sel_,items,withNone){sel_.innerHTML="";
 if(withNone){const o=document.createElement("option");o.value="";o.textContent="（不指定，使用 rootfs 內建 kernel）";sel_.appendChild(o)}
 items.forEach(i=>{const o=document.createElement("option");o.value=i.path;o.textContent=i.label+(i.arch?"  ["+i.arch+"]":"");sel_.appendChild(o)})}

function guess(){const r=$("rootfs").value,k=$("kernel").value;
 const m=/\.(tar\.gz|tgz)$/.test(r)?"disk":(r&&k?"ram":"disk");document.querySelector(`input[name=mode][value=${m}]`).checked=true;modeNote()}
function modeNote(){const m=document.querySelector("input[name=mode]:checked").value;
 $("modenote").textContent=m==="ram"?"RAM 模式：ESP 預設 8 GiB，rootfs（cpio.gz）必須小於 4 GiB（FAT32 限制），且必須指定 vmlinuz。"
 :"磁碟安裝：若 rootfs 內已有 /boot/vmlinuz-*，會使用 rootfs 自帶 kernel，你選的 vmlinuz 只在 rootfs 沒有 kernel 時才會被複製進去。cpio 不含 xattr/ACL，建議改用 .tar.gz。"}
function pickKernel(){const r=$("rootfs").value;if(!r)return;const dir=r.substring(0,r.lastIndexOf("/"));
 const same=S.kernels.find(k=>k.path.substring(0,k.path.lastIndexOf("/"))===dir)||S.kernels[0];$("kernel").value=same?same.path:""}

async function load(rescan){const j=await api("/api/state?all="+($("all").checked?1:0)+"&rescan="+(rescan?1:0));S=j;
 const keep=sel&&j.disks.find(d=>d.path===sel.path&&!d.live);sel=keep||null;
 const usable=j.disks.filter(d=>!d.live);if(!sel&&usable.length===1){sel=usable[0];$("parts").textContent="現有內容（將被清除）：\n"+sel.parts}
 if(!sel)$("parts").textContent=usable.length?"（請選擇一顆磁碟）":"找不到可用的 NVMe 硬碟。";
 drawDisks();const pr=$("rootfs").value;fill($("rootfs"),j.rootfs,false);if(pr)$("rootfs").value=pr;
 const pk=$("kernel").value;fill($("kernel"),j.kernels,true);if(!pr||!j.rootfs.some(r=>r.path===pr))pickKernel();else if(pk)$("kernel").value=pk;
 $("payloadnote").textContent=`找到 ${j.rootfs.length} 個 rootfs、${j.kernels.length} 個 kernel（來源：ISO 內 /payload，或 label 為 PAYLOAD 的分割區）`;
 const w=[];if(j.env.missing.length)w.push("缺少工具："+j.env.missing.join(" ")+"（燒錄會失敗，請先安裝）");
 if(!j.backend)w.push("找不到 nvme_rootfs.py");
 $("envwarn").style.display=w.length?"block":"none";$("envwarn").textContent=w.join("；");
 if(!document.querySelector("input[name=mode]:checked"))guess();modeNote()}

function opts(extra){return Object.assign({device:sel?sel.path:"",mode:document.querySelector("input[name=mode]:checked").value,
 boot_name:$("bootname").value,rootfs:$("rootfs").value,kernel:$("kernel").value,arch:$("arch").value,esp_size:$("esp").value,
 serial:$("serial").value,cmdline:$("cmdline").value,verify:$("verify").checked},extra||{})}

function busy(b){["dry","go","reboot","poweroff"].forEach(i=>$(i).disabled=b);$("cancel").disabled=!b}
async function start(body){try{await api("/api/start",body)}catch(e){alert(e.message);return}
 $("log").textContent="";logPos=0;busy(true);poll()}
async function poll(){clearTimeout(timer);let j;try{j=await api("/api/log?from="+logPos)}catch(e){timer=setTimeout(poll,1500);return}
 if(j.lines.length){const l=$("log"),at=l.scrollTop+l.clientHeight>=l.scrollHeight-8;l.textContent+=j.lines.join("\n")+"\n";if(at)l.scrollTop=l.scrollHeight}
 logPos=j.next;$("fill").style.width=j.pct+"%";$("stage").textContent=j.stage;
 $("elapsed").textContent=j.elapsed?`已用時間 ${Math.floor(j.elapsed/60)}:${String(j.elapsed%60).padStart(2,"0")}`:"";
 if(j.running){timer=setTimeout(poll,600);return}
 busy(false);if(j.rc===0)alert(j.dry?"預演完成（沒有寫入任何資料）。":"燒錄完成。\n請移除 USB 開機媒體後，按「重新啟動」從 NVMe 開機（UEFI）。");
 else if(j.rc!==null)alert("燒錄未完成（exit "+j.rc+"）。\n"+(j.error||"請查看記錄最後的 ERROR 行。"))}

$("go").onclick=()=>{const o=opts();if(!sel){alert("請先選擇目標磁碟。");return}
 $("dtext").innerHTML=`<p><b>${esc(sel.path)}</b>　${esc(sel.size_h)}　${esc(sel.model)}</p><p>rootfs：${esc(base(o.rootfs))}<br>kernel：${o.kernel?esc(base(o.kernel)):"（rootfs 內建）"}<br>模式：${o.mode==="ram"?"RAM 開機":"磁碟安裝"}</p>`;
 $("dparts").textContent=sel.parts;$("dname").textContent=sel.name;$("dconfirm").value="";$("dok").disabled=true;$("dlg").showModal()};
$("dconfirm").oninput=()=>{$("dok").disabled=$("dconfirm").value.trim()!==sel.name};
$("dcancel").onclick=()=>$("dlg").close();
$("dok").onclick=()=>{$("dlg").close();start(opts({dry_run:false,confirm:$("dconfirm").value.trim()}))};
$("dry").onclick=()=>{if(!sel){alert("請先選擇目標磁碟。");return}start(opts({dry_run:true}))};
$("cancel").onclick=async()=>{if(confirm("中止燒錄會讓 NVMe 處於不可用狀態，確定中止？"))await api("/api/cancel",{})};
$("reboot").onclick=async()=>{if(confirm("確定要重新啟動？"))try{await api("/api/power",{action:"reboot"})}catch(e){alert(e.message)}};
$("poweroff").onclick=async()=>{if(confirm("確定要關機？"))try{await api("/api/power",{action:"poweroff"})}catch(e){alert(e.message)}};
$("refresh").onclick=()=>load(true);$("all").onchange=()=>load(false);
$("rootfs").onchange=()=>{pickKernel();guess()};$("kernel").onchange=guess;
document.querySelectorAll("input[name=mode]").forEach(r=>r.onchange=modeNote);
load(true).then(()=>api("/api/log?from=0")).then(j=>{if(j.running){busy(true);poll()}}).catch(e=>{$("envwarn").style.display="block";$("envwarn").textContent="無法連到後端："+e.message});
</script></main></body></html>
"""

if __name__ == "__main__":
    sys.exit(main())
