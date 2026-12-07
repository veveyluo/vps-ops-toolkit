#!/usr/bin/env python3
"""Komari probe for containers: reports container (cgroup) and host (/proc) metrics.

Configuration is via environment variables; see README.md."""
import base64, json, os, platform, socket, ssl, struct, subprocess, sys, time
from urllib.parse import urlsplit
import threading

def note(msg):
    """状态输出；不写日志文件。"""
    sys.stdout.write('%s\n' % msg)
    sys.stdout.flush()

def _host_mem():
    """返回 (总, 已用)。/proc/meminfo 在容器里是宿主机数据。"""
    d = {}
    try:
        with open('/proc/meminfo') as f:
            for line in f:
                k, v = line.split(':', 1)
                d[k] = int(v.strip().split()[0]) * 1024
    except Exception:
        return 0, 0
    total = d.get('MemTotal', 0)
    avail = d.get('MemAvailable', 0)
    return total, max(0, total - avail)


def _host_disk():
    """statvfs('/') 在容器里返回宿主机根分区。

    ⚠️ 已用按 df 口径算：total - f_bfree（不是 f_bavail）。
    两者的差是 ext4 root 保留块（大盘上可达上百 GB），用 f_bavail 会虚高，
    和用户在 SSH 里敲 df -h 看到的数字对不上，会被当成故障。"""
    try:
        st = os.statvfs('/')
        total = st.f_blocks * st.f_frsize
        used = (st.f_blocks - st.f_bfree) * st.f_frsize
        return total, max(0, used)
    except Exception:
        return 0, 0


def _host_swap():
    try:
        d = {}
        with open('/proc/meminfo') as f:
            for line in f:
                k, v = line.split(':', 1)
                d[k] = int(v.strip().split()[0]) * 1024
        total = d.get('SwapTotal', 0)
        free = d.get('SwapFree', 0)
        return {'total': total, 'used': max(0, total - free)}
    except Exception:
        return {'total': 0, 'used': 0}


def _host_load():
    try:
        p = open('/proc/loadavg').read().split()
        return {'load1': float(p[0]), 'load5': float(p[1]), 'load15': float(p[2])}
    except Exception:
        return {'load1': 0.0, 'load5': 0.0, 'load15': 0.0}


def _host_cores():
    try:
        n = 0
        with open('/proc/cpuinfo') as f:
            for line in f:
                if line.startswith('processor'):
                    n += 1
        return n or 1
    except Exception:
        return 1


def _host_procs():
    try:
        return sum(1 for x in os.listdir('/proc') if x.isdigit())
    except Exception:
        return 0

KM_BASE = os.environ.get('KOMARI_WS_BASE', '')  # e.g. wss://komari.example.com/api/clients/v2/rpc?token=
KM_URL = KM_BASE + os.environ.get('KOMARI_TOKEN', '')
_host_token = os.environ.get('KOMARI_HOST_TOKEN', '')
KM_URL_HOST = (KM_BASE + _host_token) if _host_token else ''
# Optional latency targets: comma-separated hostnames/IPs, e.g. "dns.example.com,example.com"
KM_PING = [(i + 1, h.strip(), 0) for i, h in enumerate(os.environ.get('KOMARI_PING_TARGETS', '').split(',')) if h.strip()]
# Quota fallbacks for proot/container environments where cgroup/statvfs expose host values.
REAL_MEM_MB = int(os.environ.get('CONTAINER_MEM_MB', '0'))
REAL_DISK_MB = int(os.environ.get('CONTAINER_DISK_MB', '0'))
REAL_CORES = float(os.environ.get('CONTAINER_CORES', '0'))
KM_START = time.time()

def _cg(name):
    for p in ('/sys/fs/cgroup/%s' % name,
              '/sys/fs/cgroup/memory/%s' % name):
        try:
            v = open(p).read().strip()
            if v in ('max', ''):
                continue
            n = int(v)
            if 0 < n < (1 << 50):
                return n
        except Exception:
            continue
    return 0


def _meminfo():
    """返回 (总额, 已用)，单位字节。总额读 cgroup 上限，已用取 cgroup。"""
    total = _cg('memory.max') or REAL_MEM_MB * 1024 * 1024 or _host_mem()[0]
    used = _cg('memory.current') or 0
    return total, used


# 容器根文件系统按配额统计；用 -x 不跨挂载点，排除 bind mount。
_DISK_PATHS = ('/',)


_DISK_CACHE = {'ts': 0.0, 'val': (0, 0)}


def _disk():
    """proot 里 statvfs 可能返回宿主机磁盘，必须用套餐配额。
    已用 = 各可写目录的实际占用之和（du 会去重硬链接）。
    ⚠️ du 在 proot 下要 16 秒，绝不能每轮调用——缓存 300 秒，否则上报
    间隔被拖到 16 秒，面板上流量数字跳动明显比官方 Go agent 慢。"""
    total = REAL_DISK_MB * 1024 * 1024 or _host_disk()[0]
    now_t = time.time()
    if now_t - _DISK_CACHE['ts'] < 300 and _DISK_CACHE['val'][0]:
        return _DISK_CACHE['val']
    used_kb = 0
    try:
        out = subprocess.check_output(['du', '-skx', '--'] + list(_DISK_PATHS),
                                      stderr=subprocess.DEVNULL, timeout=60)
        # du 多目录输出每行 "<kb>\t<path>"，末行是总计
        for line in out.decode('utf-8', 'ignore').splitlines():
            parts = line.split('\t')
            if len(parts) == 2 and parts[1].strip() == 'total':
                used_kb = int(parts[0])
                break
        else:
            used_kb = sum(int(l.split('\t')[0]) for l in out.decode('utf-8', 'ignore').splitlines() if '\t' in l)
    except Exception:
        pass
    val = (total, min(used_kb * 1024, total) if total else used_kb * 1024)
    _DISK_CACHE['ts'] = now_t
    _DISK_CACHE['val'] = val
    return val


def _swap():
    try:
        cur = int(open('/sys/fs/cgroup/memory.swap.current').read().strip())
        mx = open('/sys/fs/cgroup/memory.swap.max').read().strip()
        return {'total': int(mx) if mx.isdigit() else 0, 'used': cur}
    except Exception:
        return {'total': 0, 'used': 0}


def _cpu_cores():
    """容器里的真实 CPU 配额；os.cpu_count() 读到的是宿主核数，不可用。"""
    try:
        raw = open('/sys/fs/cgroup/cpu.max').read().split()
        if len(raw) == 2 and raw[0] != 'max':
            q, per = int(raw[0]), int(raw[1])
            n = max(1, int(round(q / per)))
            return n
    except Exception:
        pass
    try:
        n = int(open('/sys/fs/cgroup/cpu/cpu.cfs_quota_us').read().strip())
        per = int(open('/sys/fs/cgroup/cpu/cpu.cfs_period_us').read().strip())
        if n > 0 and per > 0:
            return max(1, int(round(n / per)))
    except Exception:
        pass
    return 1


def _cpu_name():
    try:
        with open('/proc/cpuinfo') as f:
            for line in f:
                if line.startswith('model name'):
                    return line.split(':', 1)[1].strip()[:60]
    except Exception:
        pass
    return 'generic'


def _cpu_usage():
    def snap():
        with open('/proc/stat') as f:
            v = [int(x) for x in f.readline().split()[1:9]]
        return sum(v), v[3] + v[4]
    try:
        t1, i1 = snap()
        time.sleep(1.0)
        t2, i2 = snap()
        dt, di = t2 - t1, i2 - i1
        return round((1 - di / dt) * 100, 2) if dt > 0 else 0.0
    except Exception:
        return 0.0


def _cpu_quota():
    """CPU 配额（可为小数，如 1.25），用于百分比归一。"""
    try:
        raw = open('/sys/fs/cgroup/cpu.max').read().split()
        if len(raw) == 2 and raw[0] != 'max':
            return max(0.01, int(raw[0]) / int(raw[1]))
    except Exception:
        pass
    try:
        q = int(open('/sys/fs/cgroup/cpu/cpu.cfs_quota_us').read().strip())
        per = int(open('/sys/fs/cgroup/cpu/cpu.cfs_period_us').read().strip())
        if q > 0 and per > 0:
            return q / per
    except Exception:
        pass
    return 1.0


def _cg_cpu_usage(cores):
    """容器真实 CPU 占用：按 cgroup 累计用量差分，除以真实配额折算百分比。
    读不到 cgroup 时返回 None，由调用方回退 /proc/stat。"""
    def snap():
        try:
            with open('/sys/fs/cgroup/cpu.stat') as f:
                for line in f:
                    if line.startswith('usage_usec'):
                        return int(line.split()[1]) * 1000  # ns
        except Exception:
            pass
        try:
            return int(open('/sys/fs/cgroup/cpuacct/cpuacct.usage').read())
        except Exception:
            return None
    a = snap()
    if a is None:
        return None
    time.sleep(1.0)
    b = snap()
    if b is None or b < a:
        return None
    pct = (b - a) / 1.0 / 1e9 / _cpu_quota() * 100
    return round(min(100.0, max(0.0, pct)), 2)


_LOAD_EWMA = {'ts': 0.0, 'v': (0.0, 0.0, 0.0)}


def _load_ewma(x):
    """把瞬时可运行量 x 折成 1/5/15 分钟负载（指数衰减，同内核口径）。
    容器没有独立的 loadavg，宿主值又是整台共享机的，只能按自己的用量推。"""
    now = time.time()
    st = _LOAD_EWMA
    dt = (now - st['ts']) if st['ts'] else 4.0
    st['ts'] = now
    v = list(st['v'])
    for i, T in enumerate((60.0, 300.0, 900.0)):
        a = min(1.0, max(0.0, dt) / T)
        v[i] += (x - v[i]) * a
    st['v'] = tuple(v)
    return {'load1': round(v[0], 2), 'load5': round(v[1], 2), 'load15': round(v[2], 2)}


def _proc_count():
    try:
        return sum(1 for x in os.listdir('/proc') if x.isdigit())
    except Exception:
        return 0


def _net():
    files = ('/sys/class/net/eth0/statistics/rx_bytes',
             '/sys/class/net/eth0/statistics/tx_bytes')
    try:
        return int(open(files[0]).read()), int(open(files[1]).read())
    except Exception:
        return 0, 0


def _icmp_ping(host, timeout=3.0):
    """SOCK_DGRAM ICMP Echo，依赖 ping_group_range 授权，不需要 CAP_NET_RAW。
    proot 容器里 CapEff=0 也能用，比 SOCK_RAW 兼容。"""
    try:
        ip = socket.gethostbyname(host)
    except Exception:
        return -1
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_ICMP)
    except Exception:
        return -1
    s.settimeout(timeout)
    pkt = struct.pack('!BBHHH', 8, 0, 0, 0, 1) + b'abcdefghijklmnop'
    t0 = time.time()
    try:
        s.sendto(pkt, (ip, 0))
        while True:
            buf, addr = s.recvfrom(1024)
            if addr[0] != ip:
                continue
            ihl = (buf[0] & 0x0F) * 4 if len(buf) > 20 else 0
            typ = buf[ihl] if len(buf) > ihl else -1
            if typ == 0:
                return int((time.time() - t0) * 1000)
            if typ == 3:
                return -1
    except socket.timeout:
        return -1
    except Exception:
        return -1
    finally:
        try:
            s.close()
        except Exception:
            pass


def _tcp_ping(host, port, timeout=5.0):
    try:
        t0 = time.time()
        s = socket.create_connection((host, port), timeout=timeout)
        dt = int((time.time() - t0) * 1000)
        s.close()
        return dt
    except Exception:
        return -1


def _ws_frame(obj):
    data = json.dumps(obj).encode()
    n = len(data)
    if n < 126:
        hdr = bytes([0x81, 0x80 | n])
    elif n < 65536:
        hdr = bytes([0x81, 0x80 | 126]) + n.to_bytes(2, 'big')
    else:
        hdr = bytes([0x81, 0x80 | 127]) + n.to_bytes(8, 'big')
    mask = os.urandom(4)
    return hdr + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data))


def _ws_read(sock):
    def exact(n):
        buf = b''
        while len(buf) < n:
            c = sock.recv(n - len(buf))
            if not c:
                raise ConnectionError('closed')
            buf += c
        return buf
    b1, b2 = exact(2)
    opcode, masked, ln = b1 & 0x0F, b2 & 0x80, b2 & 0x7F
    if ln == 126:
        ln = int.from_bytes(exact(2), 'big')
    elif ln == 127:
        ln = int.from_bytes(exact(8), 'big')
    mask = exact(4) if masked else None
    payload = exact(ln) if ln else b''
    if mask:
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return opcode, payload


def _drain(sock, timeout=0.1):
    out = []
    sock.settimeout(timeout)
    try:
        while True:
            out.append(_ws_read(sock))
    except (socket.timeout, BlockingIOError):
        pass
    finally:
        sock.settimeout(15)
    return out


def _handle(opcode, data, sock):
    if opcode == 0x8:
        raise ConnectionError('server close')
    if opcode == 0x9:
        mask = os.urandom(4)
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        if len(data) < 126:
            hdr = bytes([0x8A, 0x80 | len(data)])
        elif len(data) < 65536:
            hdr = bytes([0x8A, 0x80 | 126]) + len(data).to_bytes(2, 'big')
        else:
            hdr = bytes([0x8A, 0x80 | 127]) + len(data).to_bytes(8, 'big')
        sock.sendall(hdr + mask + payload)
        return
    if opcode not in (0x1, 0x2) or not data:
        return
    try:
        msg = json.loads(data.decode('utf-8', 'ignore'))
    except Exception:
        return
    if not isinstance(msg, dict) or 'method' not in msg:
        return
    mid = msg.get('id')
    result = {'ok': True}
    if msg.get('method') == 'agent.exec':
        result = {'exitCode': 127, 'stdout': '', 'stderr': 'disabled'}
    if mid is not None:
        sock.sendall(_ws_frame({'jsonrpc': '2.0', 'id': mid, 'result': result}))


def _ssl_ctx():
    ctx = ssl.create_default_context()
    for ca in ('/root/.ca-bundle.crt', '/etc/ssl/certs/ca-certificates.crt'):
        if os.path.exists(ca):
            try:
                ctx.load_verify_locations(ca)
                break
            except Exception:
                pass
    return ctx


def monitor_loop(url, collect, label=''):
    """collect: dict(kind='container'|'host')，决定用哪套采集函数。"""
    _state = {'rx': None, 'tx': None, 'ts': None}
    while True:
        sock = None
        try:
            parts = urlsplit(url)
            if parts.scheme not in ('ws', 'wss') or not parts.hostname:
                raise ValueError('KOMARI_WS_BASE must be a ws:// or wss:// URL')
            host = parts.hostname
            port = parts.port or (443 if parts.scheme == 'wss' else 80)
            path = parts.path or '/'
            if parts.query:
                path += '?' + parts.query
            raw = socket.create_connection((host, port), timeout=15)
            sock = _ssl_ctx().wrap_socket(raw, server_hostname=host) if parts.scheme == 'wss' else raw
            sock.settimeout(15)
            key = base64.b64encode(os.urandom(16)).decode()
            sock.sendall((
                'GET %s HTTP/1.1\r\nHost: %s\r\n'
                'Upgrade: websocket\r\nConnection: Upgrade\r\n'
                'Sec-WebSocket-Key: %s\r\n'
                'Sec-WebSocket-Version: 13\r\n\r\n'
                % (path, host, key)).encode())
            buf = b''
            while b'\r\n\r\n' not in buf:
                c = sock.recv(4096)
                if not c:
                    raise ConnectionError('handshake closed')
                buf += c
            if b' 101 ' not in buf.split(b'\r\n')[0]:
                raise ConnectionError('handshake failed')
            note('[monitor %s] connected' % (label or collect))

            if collect == 'host':
                total_mem, _ = _host_mem()
                total_disk, _ = _host_disk()
                cores = _host_cores()
                vtype, ver = 'physical', 'wk-1'
            else:
                total_mem = _cg('memory.max') or REAL_MEM_MB * 1024 * 1024 or _host_mem()[0]
                total_disk = REAL_DISK_MB * 1024 * 1024 or _host_disk()[0]
                cores = REAL_CORES or _cpu_cores()
                vtype, ver = 'container', 'wk-1'
            sock.sendall(_ws_frame({'jsonrpc': '2.0', 'id': 'bi',
                'method': 'agent.basicInfo', 'params': {'info': {
                    'arch': platform.machine() or 'amd64',
                    'cpu_cores': cores, 'cpu_physical_cores': cores,
                    'cpu_name': _cpu_name(),
                    'os': '%s %s' % (platform.system(), platform.release()),
                    'kernel_version': platform.release() or 'unknown',
                    'virtualization': vtype,
                    'mem_total': total_mem, 'swap_total': 0,
                    'disk_total': total_disk,
                    'version': ver, 'ipv4': ''}}}))

            last_basic, seq, last_ping = time.time(), 0, 0.0
            while True:
                for op, d in _drain(sock):
                    _handle(op, d, sock)

                seq += 1
                cpu = _cpu_usage() if collect == 'host' else _cg_cpu_usage(cores)
                if cpu is None:
                    cpu = _cpu_usage()
                if collect == 'host':
                    mt, mu = _host_mem()
                    dt_, du = _host_disk()
                    sw = _host_swap()
                    ld = _host_load()
                    pc = _host_procs()
                else:
                    mt, mu = _meminfo()
                    dt_, du = _disk()
                    sw = _swap()
                    # 宿主 loadavg 是整台共享机的，
                    # 直接塞给 1 核容器完全对不上；按配额折算的用量做 EWMA，
                    # 1/5/15 分钟三个值都有真实动态，不再写死 0。
                    ld = _load_ewma(cpu / 100.0 * cores)
                    pc = _proc_count()
                rx, tx = _net()
                now = time.time()
                up = down = 0
                if _state['ts']:
                    delta = now - _state['ts']
                    if delta > 0:
                        up = max(0, int((tx - _state['rx']) / delta))
                        down = max(0, int((rx - _state['tx']) / delta))
                _state.update(rx=rx, tx=tx, ts=now)

                sock.sendall(_ws_frame({'jsonrpc': '2.0', 'id': 'r%d' % seq,
                    'method': 'agent.report', 'params': {'report': {
                        'cpu': {'usage': cpu, 'cores': int(cores),
                                'arch': platform.machine() or 'amd64',
                                'name': _cpu_name()},
                        'ram': {'total': mt, 'used': mu},
                        'swap': sw,
                        'load': ld,
                        'disk': {'total': dt_, 'used': du},
                        'network': {'up': up, 'down': down,
                                    'totalUp': tx, 'totalDown': rx},
                        'connections': {'tcp': 0, 'udp': 0},
                        'uptime': int(time.time() - KM_START),
                        'process': pc, 'message': ''},
                    'ack_event_ids': []}}))

                if now - last_ping >= 60:
                    last_ping = now
                    for tid, phost, _pport in KM_PING:
                        lat = _icmp_ping(phost)
                        sock.sendall(_ws_frame({'jsonrpc': '2.0',
                            'id': 'p%d%d' % (tid, seq),
                            'method': 'agent.pingResult',
                            'params': {'task_id': tid, 'ping_type': 'icmp',
                                       'value': lat}}))

                if now - last_basic > 3600:
                    last_basic = now
                    sock.sendall(_ws_frame({'jsonrpc': '2.0', 'id': 'bi2',
                        'method': 'agent.basicInfo',
                        'params': {'info': {'version': 'wk-1'}}}))
                time.sleep(5)
        except Exception as e:
            note('[monitor %s] %s: %s' % (label or collect, type(e).__name__, e))
            try:
                sock and sock.close()
            except Exception:
                pass
            time.sleep(10)

# ─────────────────── 入口 ───────────────────

if __name__ == '__main__':
    if not KM_BASE or not os.environ.get('KOMARI_TOKEN'):
        raise SystemExit('Set KOMARI_WS_BASE and KOMARI_TOKEN')
    if KM_URL_HOST:
        threading.Thread(target=monitor_loop, args=(KM_URL, 'container', 'container'), daemon=True).start()
        monitor_loop(KM_URL_HOST, 'host', 'host')
    else:
        monitor_loop(KM_URL, 'container', 'container')
