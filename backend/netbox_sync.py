"""Proxmox → NetBox / Kener の自動同期パイプライン。

- 毎分 Proxmox の構成指紋（fingerprint）を取り、変化した時だけ同期を実行（反映 ≤ 約1分）
- NetBox: VM/LXC・インターフェース・IP を差分同期。IP 変更は付け替え、
  同期署名（IP description = "<vm> <if>"、VM description = "VM/LXC <id>"）を持つ
  余剰エントリだけを削除する（手動登録には触らない）
- Kener: 静的 IP を持つゲストに PING モニタを自動作成（tag "auto-<name>"）。
  IP 変更に追従し、ゲスト消滅で削除。手動モニタが既にその IP を見ていればスキップ。
  除外: vmid 200-299（テスト）と vyos-router（手動監視済み）
"""
import json
import re
import time
import hashlib
import logging
import threading
import urllib.request
import urllib.parse
import urllib.error

logger = logging.getLogger(__name__)

SIG = re.compile(r'^(VM|LXC) \d+')
IP_RE = re.compile(r'(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})')

# vyos はトランク構成で config に IP が出ないため設計値を補う
VYOS_IPS = [("br0.1", "172.31.255.1/24", "MGMT GW"),
            ("br0.4", "192.168.4.1/22", "USER GW"),
            ("br0.8", "192.168.8.1/24", "SERVER GW"),
            ("eth2", "210.156.3.8/28", "WAN")]

KENER_EXCLUDE_NAMES = {'vyos-router', 'kener'}  # kener の自己PINGは無意味（死ねば監視ごと止まる）


class NetBoxSync:
    def __init__(self, proxmox_client, netbox_url, netbox_token, node='gfo',
                 kener_url='', kener_key=''):
        self.px = proxmox_client
        self.base = netbox_url.rstrip('/') + '/api'
        self.token = netbox_token
        self.node = node
        self.kener_url = (kener_url or '').rstrip('/')
        self.kener_key = kener_key or ''
        self.last = None
        self._lock = threading.Lock()

    # ---------- NetBox API ----------
    def _api(self, method, path, data=None, params=None):
        url = self.base + path
        if params:
            url += '?' + urllib.parse.urlencode(params)
        body = json.dumps(data).encode() if data is not None else None
        req = urllib.request.Request(url, data=body, method=method)
        req.add_header('Authorization', 'Token ' + self.token)
        req.add_header('Content-Type', 'application/json')
        req.add_header('Accept', 'application/json')
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                return json.loads(r.read().decode() or '{}')
        except urllib.error.HTTPError as e:
            raise RuntimeError(f'{method} {path} -> {e.code}: {e.read().decode()[:300]}')

    def _goc(self, path, lookup, payload, label, stats):
        try:
            r = self._api('GET', path, params=lookup)
            if r.get('count', 0) > 0:
                stats['existing'] += 1
                return r['results'][0]
            obj = self._api('POST', path, payload)
            stats['created'].append(label)
            return obj
        except Exception as e:
            stats['failed'].append(f'{label}: {e}')
            return None

    # ---------- Kener API ----------
    def _kener_api(self, method, path, data=None):
        body = json.dumps(data).encode() if data is not None else None
        req = urllib.request.Request(self.kener_url + path, data=body, method=method)
        req.add_header('Authorization', 'Bearer ' + self.kener_key)
        req.add_header('Content-Type', 'application/json')
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode() or '{}')

    # ---------- Proxmox 実態の収集 ----------
    def collect_guests(self):
        guests = []
        for kind, ep in (('vm', 'qemu'), ('lxc', 'lxc')):
            for it in self.px._request('GET', f'/nodes/{self.node}/{ep}'):
                vmid = int(it['vmid'])
                cfg = self.px.get_vm_config(self.node, vmid, ep)
                d = {'vmid': vmid, 'kind': kind,
                     'name': cfg.get('hostname') or cfg.get('name') or it.get('name'),
                     'cores': int(cfg.get('cores', 1) or 1),
                     'memory': int(cfg.get('memory', 0) or 0),
                     'nets': []}
                for k, v in cfg.items():
                    if re.fullmatch(r'net\d+', k):
                        n = {'if': k}
                        for kv in str(v).split(','):
                            if '=' in kv:
                                a, b = kv.split('=', 1)
                                n[a] = b
                        d['nets'].append(n)
                d['nets'].sort(key=lambda n: n['if'])
                guests.append(d)
        guests.sort(key=lambda g: g['vmid'])
        return guests

    def fingerprint(self):
        """変化検知用の指紋。(fp, guests) を返し、guests は run() に再利用できる"""
        guests = self.collect_guests()
        fp = hashlib.sha256(json.dumps(guests, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        return fp, guests

    # ---------- IP の差分同期 ----------
    def _upsert_ip(self, addr, itf_id, desc, stats):
        """IP を interface に割り当てる。既存で割当先/説明が違えば付け替える"""
        try:
            r = self._api('GET', '/ipam/ip-addresses/', params={'address': addr})
            if r.get('count', 0) > 0:
                ip = r['results'][0]
                if int(ip.get('assigned_object_id') or 0) != int(itf_id) \
                        or (ip.get('description') or '') != desc:
                    self._api('PATCH', f"/ipam/ip-addresses/{ip['id']}/",
                              {'assigned_object_type': 'virtualization.vminterface',
                               'assigned_object_id': itf_id, 'description': desc})
                    stats['updated'].append(f'ip-move:{addr}')
                else:
                    stats['existing'] += 1
            else:
                self._api('POST', '/ipam/ip-addresses/',
                          {'address': addr, 'status': 'active',
                           'assigned_object_type': 'virtualization.vminterface',
                           'assigned_object_id': itf_id, 'description': desc})
                stats['created'].append(f'ip:{addr}')
        except Exception as e:
            stats['failed'].append(f'ip:{addr}: {e}')

    def _reconcile_iface_ips(self, itf_id, vm_name, ifname, desired, stats):
        """このインターフェースに残る、同期署名付きの余剰 IP を削除（IP 変更の追従）"""
        try:
            cur = self._api('GET', '/ipam/ip-addresses/',
                            params={'vminterface_id': itf_id, 'limit': 100})
            for ip in cur.get('results', []):
                if ip['address'] in desired:
                    continue
                if (ip.get('description') or '') == f'{vm_name} {ifname}':
                    self._api('DELETE', f"/ipam/ip-addresses/{ip['id']}/")
                    stats['updated'].append(f'ip-del:{ip["address"]}')
        except Exception as e:
            stats['failed'].append(f'reconcile {vm_name}/{ifname}: {e}')

    # ---------- 同期本体 ----------
    def run(self, guests=None):
        with self._lock:
            return self._run(guests)

    def _run(self, guests=None):
        started = time.time()
        stats = {'created': [], 'existing': 0, 'updated': [], 'failed': [],
                 'removed': [], 'kener': []}
        if guests is None:
            try:
                guests = self.collect_guests()
            except Exception as e:
                logger.error(f'netbox-sync: Proxmox 取得失敗: {e}')
                self.last = {'ok': False, 'error': str(e), 'ts': int(started)}
                return self.last
        if not guests:
            self.last = {'ok': False, 'error': 'Proxmox returned no guests; skip', 'ts': int(started)}
            return self.last

        cluster = self._goc('/virtualization/clusters/', {'name': self.node},
                            {'name': self.node, 'status': 'active'}, f'cluster:{self.node}', stats)
        if not cluster:
            self.last = {'ok': False, 'error': 'cluster lookup failed', 'ts': int(started)}
            return self.last
        tag_test = None
        try:
            r = self._api('GET', '/extras/tags/', params={'slug': 'test'})
            tag_test = r['results'][0] if r.get('count') else None
        except Exception:
            pass

        for g in guests:
            vmid, name = g['vmid'], g['name']
            if not name:
                continue
            is_test = 200 <= vmid < 300
            desc = f"{'VM' if g['kind'] == 'vm' else 'LXC'} {vmid}" \
                   + ('（テスト用・本番対象外）' if is_test else '')
            payload = {'name': name, 'cluster': cluster['id'], 'status': 'active',
                       'vcpus': g['cores'], 'memory': g['memory'], 'description': desc}
            if is_test and tag_test:
                payload['tags'] = [{'id': tag_test['id']}]
            vm = self._goc('/virtualization/virtual-machines/', {'name': name}, payload,
                           f'vm:{vmid}/{name}', stats)
            if not vm:
                continue
            # スペック変更の追従（同期署名を持つものだけ）
            try:
                if SIG.match(vm.get('description') or ''):
                    cur_v = float(vm.get('vcpus') or 0)
                    cur_m = int(vm.get('memory') or 0)
                    if cur_v != float(g['cores']) or cur_m != g['memory'] \
                            or (vm.get('description') or '') != desc:
                        self._api('PATCH', f"/virtualization/virtual-machines/{vm['id']}/",
                                  {'vcpus': g['cores'], 'memory': g['memory'], 'description': desc})
                        stats['updated'].append(f'vm:{name}')
            except Exception as e:
                stats['failed'].append(f'vm-update:{name}: {e}')

            if name == 'vyos-router':
                for ifname, addr, dsc in VYOS_IPS:
                    itf = self._goc('/virtualization/interfaces/',
                                    {'virtual_machine_id': vm['id'], 'name': ifname},
                                    {'virtual_machine': vm['id'], 'name': ifname, 'enabled': True},
                                    f'iface:{name}/{ifname}', stats)
                    if itf:
                        self._goc('/ipam/ip-addresses/', {'address': addr},
                                  {'address': addr, 'status': 'active',
                                   'assigned_object_type': 'virtualization.vminterface',
                                   'assigned_object_id': itf['id'], 'description': dsc},
                                  f'ip:{addr}', stats)
                continue

            for n in g['nets']:
                ifname = n.get('name') or n.get('if')
                vtag = n.get('tag')
                itf = self._goc('/virtualization/interfaces/',
                                {'virtual_machine_id': vm['id'], 'name': ifname},
                                {'virtual_machine': vm['id'], 'name': ifname, 'enabled': True,
                                 'description': f'VLAN {vtag}' if vtag else 'untagged（ネイティブVLAN1）'},
                                f'iface:{name}/{ifname}', stats)
                if not itf:
                    continue
                ip = n.get('ip')
                desired = set()
                if ip and ip not in ('dhcp', 'manual'):
                    desired.add(ip)
                    self._upsert_ip(ip, itf['id'], f'{name} {ifname}', stats)
                self._reconcile_iface_ips(itf['id'], name, ifname, desired, stats)

        # ---------- 消滅ゲストの掃除（同期署名を持つものだけ） ----------
        live_names = {g['name'] for g in guests}
        try:
            r = self._api('GET', '/virtualization/virtual-machines/',
                          params={'cluster_id': cluster['id'], 'limit': 500})
            for vm in r.get('results', []):
                if vm['name'] in live_names:
                    continue
                if not SIG.match(vm.get('description') or ''):
                    continue
                ifs = self._api('GET', '/virtualization/interfaces/',
                                params={'virtual_machine_id': vm['id'], 'limit': 100})
                for itf in ifs.get('results', []):
                    ips = self._api('GET', '/ipam/ip-addresses/',
                                    params={'vminterface_id': itf['id'], 'limit': 100})
                    for ip in ips.get('results', []):
                        self._api('DELETE', f"/ipam/ip-addresses/{ip['id']}/")
                self._api('DELETE', f"/virtualization/virtual-machines/{vm['id']}/")
                stats['removed'].append(vm['name'])
                logger.info(f"netbox-sync: 消滅ゲストを削除: {vm['name']}")
        except Exception as e:
            stats['failed'].append(f'cleanup: {e}')

        # ---------- Kener PING モニタの自動登録 ----------
        if self.kener_url and self.kener_key:
            try:
                self._kener_sync(guests, live_names, stats)
            except Exception as e:
                stats['failed'].append(f'kener: {e}')

        self.last = {'ok': not stats['failed'], 'ts': int(started),
                     'took_sec': round(time.time() - started, 1),
                     'guests': len(guests),
                     'created': stats['created'], 'existing': stats['existing'],
                     'updated': stats['updated'], 'removed': stats['removed'],
                     'kener': stats['kener'], 'failed': stats['failed']}
        logger.info(f"netbox-sync: guests={len(guests)} created={len(stats['created'])} "
                    f"updated={len(stats['updated'])} removed={len(stats['removed'])} "
                    f"kener={stats['kener'] or '-'} failed={len(stats['failed'])}")
        return self.last

    # ---------- Kener 自動登録 ----------
    @staticmethod
    def _guest_ip(g):
        for n in g['nets']:
            ip = n.get('ip')
            if ip and ip not in ('dhcp', 'manual'):
                return ip.split('/')[0]
        return None

    def _kener_sync(self, guests, live_names, stats):
        r = self._kener_api('GET', '/api/v4/monitors')
        mons = r if isinstance(r, list) else r.get('monitors', r.get('data', []))
        by_tag = {m.get('tag'): m for m in mons}
        used_ips = set()
        for m in mons:
            if (m.get('tag') or '').startswith('auto-'):
                continue  # 自動分は used 扱いにしない（更新判定は by_tag 側で行う）
            td = m.get('type_data') or {}
            if isinstance(td, str):
                try:
                    td = json.loads(td)
                except Exception:
                    td = {}
            used_ips.update(IP_RE.findall(json.dumps(td)))

        for g in guests:
            name = g['name']
            if not name or 200 <= g['vmid'] < 300 or name in KENER_EXCLUDE_NAMES:
                continue
            ip = self._guest_ip(g)
            if not ip:
                continue
            tag = f'auto-{name}'
            try:
                existing = by_tag.get(tag)
                if existing:
                    td = existing.get('type_data') or {}
                    if isinstance(td, str):
                        try:
                            td = json.loads(td)
                        except Exception:
                            td = {}
                    hosts = td.get('hosts') or [{}]
                    if hosts and hosts[0].get('host') != ip:
                        self._kener_api('PATCH', f'/api/v4/monitors/{urllib.parse.quote(tag)}', {
                            'type_data': {'hosts': [{'type': 'IP4', 'host': ip,
                                                     'timeout': 5000, 'count': 3}]}})
                        stats['kener'].append(f'update:{name}->{ip}')
                    continue
                if ip in used_ips:
                    continue  # 手動モニタが既にこの IP を見ている
                self._kener_api('POST', '/api/v4/monitors', {
                    'name': name, 'tag': tag, 'monitor_type': 'PING',
                    'cron': '* * * * *', 'status': 'ACTIVE', 'default_status': 'UP',
                    'category_name': 'Home', 'description': '自動登録（NetBox同期）',
                    'type_data': {'hosts': [{'type': 'IP4', 'host': ip,
                                             'timeout': 5000, 'count': 3}]}})
                stats['kener'].append(f'create:{name}({ip})')
            except Exception as e:
                stats['failed'].append(f'kener:{name}: {e}')

        # 消滅ゲストの自動モニタを削除（DELETE 不可なら INACTIVE 化）
        for m in mons:
            tag = m.get('tag') or ''
            if not tag.startswith('auto-'):
                continue
            if tag[len('auto-'):] in live_names:
                continue
            try:
                self._kener_api('DELETE', f'/api/v4/monitors/{urllib.parse.quote(tag)}')
                stats['kener'].append(f'delete:{tag}')
            except Exception:
                try:
                    self._kener_api('PATCH', f'/api/v4/monitors/{urllib.parse.quote(tag)}',
                                    {'status': 'INACTIVE'})
                    stats['kener'].append(f'deactivate:{tag}')
                except Exception as e:
                    stats['failed'].append(f'kener-remove:{tag}: {e}')
