"""統合トポロジのリンクごとにトラフィック利用率を算出する。

Shumoku の色分けは「サーバが返した utilization(%)」をそのまま色に変換するだけなので、
ここで % まで計算して返す。クライアントは計算しない。

データ源は2つ:
  1) Proxmox rrddata … VM/LXC のリンク（netin/netout は bytes/sec）
  2) Zabbix SNMP    … 物理リンク（WAN / SW01 / AP。値は既に bps）
⚠ PCIパススルーされた X710 は Proxmox からは見えないので、WAN と LAN-TRUNK は
  Zabbix でしか取れない。逆に vyos の rrddata は net0(vmbr0側)だけを表すので、
  trunk リンクの実測そのものになる。
"""
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

logger = logging.getLogger(__name__)

VIRTUAL_LINK_BPS = int(os.getenv('VIRTUAL_LINK_BPS', str(10 * 10**9)))
FRESH_WINDOW_SEC = int(os.getenv('METRICS_FRESH_WINDOW_SEC', '600'))

# Shumoku のノード名 -> Zabbix のホスト名
ZABBIX_HOST_OF_NODE = {
    "vyos-router": "vyos",
    "SW01": "FS-s3100",
    "AP-505-2": "Aruba-IAP505",
    # AP-505-1 は仮想コントローラ(Aruba-IAP505)経由。リンクの実測は SW01 側から取る。
    # ホストの管理SVI。Proxmox API では取れないので gfo に snmpd を入れて Zabbix 経由にした。
    "host-vlan8": "gfo",
}

# ポート名が機器側と一致しない場合の対応表。
# 依頼書は SW01 の AP 用ポートを Ge0/1-0/2 としているが、実機の Zabbix 上は
# Fi0/1 / Fi0/2（Gi0/3〜Gi0/10 は全て down、Xs0/2 も down で未使用）。
# AP の対応は 2026-08-04 に実測で確定: AP-505-1(172.31.255.20) 宛に ping 715KB を
# 流したところ Fi0/2.out が +607KB（Fi0/1 は +762B）→ **番号順とは逆**だった。
ZABBIX_IFACE_ALIAS = {
    "FS-s3100": {
        "Te0/1": "Xs0/1",   # vyos eth1 への 10G アップリンク（実測で一致を確認）
        "Te0/2": "Xs0/2",   # 未使用
        "Ge0/1": "Fi0/2",   # AP-505-1（実測で確定）
        "Ge0/2": "Fi0/1",   # AP-505-2
    },
}

# 速度が取れない/信用できない場合の既定値
DEFAULT_PHYS_BPS = int(os.getenv('DEFAULT_PHYS_BPS', str(10 * 10**9)))


def _pct(bps, cap):
    if not cap or cap <= 0:
        return 0
    return min(100.0, bps / cap * 100)


def _mk(in_bps, out_bps, cap):
    """0 より大きいトラフィックが 0% に丸められて無色になるのを防ぐ"""
    iu, ou = _pct(in_bps, cap), _pct(out_bps, cap)
    return {
        'status': 'up',
        'utilization': int(max(iu, ou)) or (1 if max(in_bps, out_bps) > 0 else 0),
        'inUtilization': int(iu) or (1 if in_bps > 0 else 0),
        'outUtilization': int(ou) or (1 if out_bps > 0 else 0),
        'inBps': int(in_bps),
        'outBps': int(out_bps),
    }


def _zabbix_key(node, port):
    host = ZABBIX_HOST_OF_NODE.get(node)
    if not host or not port:
        return None
    ifname = ZABBIX_IFACE_ALIAS.get(host, {}).get(port, port)
    return (host, ifname)


def _from_zabbix(links, stats, now):
    """物理リンクを Zabbix の実測で埋める。端点のどちらかが引ければ採用。"""
    out = {}
    for lk in links or []:
        for side in ('from', 'to'):
            ep = lk.get(side) or {}
            key = _zabbix_key(ep.get('node'), ep.get('port'))
            rec = stats.get(key) if key else None
            if not rec:
                continue
            if now - int(rec.get('clock') or 0) > FRESH_WINDOW_SEC:
                out[lk['id']] = {'status': 'unknown'}
                break
            in_bps = float(rec.get('in') or 0)
            out_bps = float(rec.get('out') or 0)
            # 端点の向きで in/out が入れ替わる。リンクの from 側から見た向きに揃える。
            if side == 'to':
                in_bps, out_bps = out_bps, in_bps
            cap = rec.get('speed') or DEFAULT_PHYS_BPS
            out[lk['id']] = _mk(in_bps, out_bps, cap)
            break
    return out


# netstat は累積カウンタなので差分でレートにする。
# ⚠ 「前回値との差分」方式は呼び出し元が複数あると破綻する（実際に較正テストで実証）:
#   Shumoku の定期ポーリングと手動呼び出しが交錯すると測定窓が細切れになり、
#   dt<2s で全破棄 → rrddata フォールバックに落ちて複数NICゲストが同一値になる。
# → サンプル履歴を持ち、「TARGET_WINDOW 秒前に最も近いサンプルとの差分」を取る。
#   カウンタは単調増加なので、どの2点間の平均も正しい。呼び出し頻度に依存しない。
import threading

_HIST_LOCK = threading.Lock()
_NETSTAT_HIST = {}   # {(vmid, dev): [(epoch, in_bytes, out_bytes), ...] 古い順}
HIST_KEEP_SEC = int(os.getenv('NETSTAT_HIST_KEEP_SEC', '180'))
MIN_WINDOW_SEC = float(os.getenv('NETSTAT_MIN_WINDOW_SEC', '5'))
TARGET_WINDOW_SEC = float(os.getenv('NETSTAT_TARGET_WINDOW_SEC', '30'))


def _netstat_rates(proxmox_client, node_name, now):
    """{(vmid, dev): (in_bps, out_bps)}。履歴が MIN_WINDOW 未満のキーは含まれない。"""
    rows = proxmox_client.get_netstat(node_name)
    rates = {}
    with _HIST_LOCK:
        for r in rows or []:
            try:
                key = (int(r.get('vmid')), r.get('dev'))
                cur = (now, float(r.get('in') or 0), float(r.get('out') or 0))
            except (TypeError, ValueError):
                continue
            hist = _NETSTAT_HIST.setdefault(key, [])
            # カウンタ巻き戻し（ゲスト再起動）は履歴を仕切り直す
            if hist and (cur[1] < hist[-1][1] or cur[2] < hist[-1][2]):
                hist.clear()
            hist.append(cur)
            # 古いサンプルを間引く
            cutoff = now - HIST_KEEP_SEC
            while len(hist) > 2 and hist[1][0] <= cutoff:
                hist.pop(0)
            # TARGET_WINDOW 前に最も近い（かつ MIN_WINDOW 以上前の）サンプルを基準にする
            base = None
            best = None
            for s in hist[:-1]:
                age = now - s[0]
                if age < MIN_WINDOW_SEC:
                    break
                d = abs(age - TARGET_WINDOW_SEC)
                if best is None or d < best:
                    best, base = d, s
            if base is None:
                continue
            dt = cur[0] - base[0]
            if dt <= 0:
                continue
            rates[key] = ((cur[1] - base[1]) / dt * 8, (cur[2] - base[2]) / dt * 8)
    return rates


def _latest_sample(rows):
    for row in reversed(rows or []):
        if row.get('netin') is not None or row.get('netout') is not None:
            return row
    return None


def _from_proxmox(proxmox_client, node_name, link_owner, now):
    """ゲストのリンクを埋める。NIC単位の netstat 差分を優先し、
    初回など差分が取れない場合は rrddata（ゲスト単位の合計）で代替する。"""
    try:
        nsr = _netstat_rates(proxmox_client, node_name, now)
    except Exception as e:
        logger.warning(f"netstat rates unavailable: {e}")
        nsr = {}

    guests = {}
    for owner in link_owner.values():
        cands = owner.get('members') if owner.get('kind') == 'aggregate' else [owner]
        for o in cands or []:
            vmid, vtype = o.get('vmid'), o.get('vtype')
            if vmid is not None and vtype:
                guests[(vmid, vtype)] = True

    samples = {}
    if guests:
        with ThreadPoolExecutor(max_workers=8) as ex:
            futs = {ex.submit(proxmox_client.get_rrddata, node_name, vmid, vtype): (vmid, vtype)
                    for (vmid, vtype) in guests}
            for f in as_completed(futs):
                key = futs[f]
                try:
                    samples[key] = _latest_sample(f.result())
                except Exception as e:
                    logger.warning(f"rrddata failed for {key}: {e}")
                    samples[key] = None

    def fresh(row):
        return row and (now - float(row.get('time') or 0)) <= FRESH_WINDOW_SEC

    out = {}
    for link_id, owner in link_owner.items():
        def one(o):
            """1ゲストNIC分の (in_bps, out_bps)。取れなければ None"""
            r = nsr.get((o.get('vmid'), o.get('dev')))
            if r:
                return r
            row = samples.get((o.get('vmid'), o.get('vtype')))
            if fresh(row):
                # rrddata は bytes/sec。Shumoku は bps を期待するので 8 倍する。
                return (float(row.get('netin') or 0) * 8, float(row.get('netout') or 0) * 8)
            return None

        if owner.get('kind') == 'aggregate':
            # VLAN 中継リンクは配下ゲストの合計。単一の所有者がいないため。
            vals = [v for v in (one(o) for o in owner.get('members') or []) if v]
            if not vals:
                out[link_id] = {'status': 'unknown'}
                continue
            out[link_id] = _mk(sum(v[0] for v in vals), sum(v[1] for v in vals),
                               VIRTUAL_LINK_BPS)
            continue

        v = one(owner)
        if not v:
            out[link_id] = {'status': 'unknown'}
            continue
        out[link_id] = _mk(v[0], v[1], float(owner.get('bandwidth') or VIRTUAL_LINK_BPS))
    return out


def build_link_metrics(proxmox_client, node_name, link_owner, links=None, zabbix_client=None):
    now = time.time()
    result = _from_proxmox(proxmox_client, node_name, link_owner or {}, now)

    if zabbix_client and links:
        try:
            stats = zabbix_client.interface_stats()
            zres = _from_zabbix(links, stats, now)
            # 物理実測のほうが正確なので Zabbix を優先して上書きする
            result.update(zres)
            logger.info(f"Zabbix metrics: {len(zres)} links from {len(stats)} interfaces")
        except Exception as e:
            logger.warning(f"Zabbix metrics unavailable: {e}")

    return result
