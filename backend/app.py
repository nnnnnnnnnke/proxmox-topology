from flask import Flask, jsonify, request
from flask_cors import CORS
import os
import logging
import threading
import time
from proxmox_client import ProxmoxClient
from topology_analyzer import TopologyAnalyzer
from netbox_client import NetBoxClient
from unified import UnifiedGraphBuilder
from link_metrics import build_link_metrics
from zabbix_client import ZabbixClient
from netbox_sync import NetBoxSync

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

app = Flask(__name__)
CORS(app)

PROXMOX_HOST = os.getenv('PROXMOX_HOST', 'https://localhost:8006')
PROXMOX_TOKEN_ID = os.getenv('PROXMOX_TOKEN_ID', '')
PROXMOX_TOKEN_SECRET = os.getenv('PROXMOX_TOKEN_SECRET', '')
VERIFY_SSL = os.getenv('VERIFY_SSL', 'false').lower() == 'true'
CACHE_TTL = int(os.getenv('CACHE_TTL', '30'))

try:
    proxmox_client = ProxmoxClient(
        host=PROXMOX_HOST,
        token_id=PROXMOX_TOKEN_ID,
        token_secret=PROXMOX_TOKEN_SECRET,
        verify_ssl=VERIFY_SSL
    )
    logger.info(f"Proxmox client initialized for host: {PROXMOX_HOST}")
except Exception as e:
    logger.error(f"Failed to initialize Proxmox client: {e}")
    proxmox_client = None

PVE_NODE_NAME = os.getenv('PVE_HOST_NAME', 'gfo')
ZABBIX_URL = os.getenv('ZABBIX_URL', '')
ZABBIX_TOKEN = os.getenv('ZABBIX_TOKEN', '')
zabbix_client = None
if ZABBIX_URL and ZABBIX_TOKEN:
    zabbix_client = ZabbixClient(ZABBIX_URL, ZABBIX_TOKEN,
                                 os.getenv('ZABBIX_VERIFY_SSL', 'false').lower() == 'true')
    logger.info(f"Zabbix client initialized for: {ZABBIX_URL}")
else:
    logger.info("Zabbix not configured; 物理リンクの実測は取得しない")
AKVORADO_URL = os.getenv('AKVORADO_URL', 'http://192.168.8.12:8081')
VLOGS_URL = os.getenv('VLOGS_URL', 'http://192.168.8.26:9428')
KENER_URL = os.getenv('KENER_URL', '')
KENER_API_KEY = os.getenv('KENER_API_KEY', '')
NETBOX_URL = os.getenv('NETBOX_URL', '')
NETBOX_TOKEN = os.getenv('NETBOX_TOKEN', '')
netbox_client = None
if NETBOX_URL and NETBOX_TOKEN:
    try:
        netbox_client = NetBoxClient(NETBOX_URL, NETBOX_TOKEN,
                                     os.getenv('NETBOX_VERIFY_SSL', 'false').lower() == 'true')
        logger.info(f"NetBox client initialized for: {NETBOX_URL}")
    except Exception as e:
        logger.error(f"Failed to initialize NetBox client: {e}")
else:
    logger.info("NetBox not configured; /api/topology/unified will be unavailable")

# --- Proxmox → NetBox 自動同期（30分毎） ---
netbox_sync = None
if proxmox_client and NETBOX_URL and NETBOX_TOKEN:
    netbox_sync = NetBoxSync(proxmox_client, NETBOX_URL, NETBOX_TOKEN, PVE_NODE_NAME,
                             kener_url=KENER_URL, kener_key=KENER_API_KEY)
    NETBOX_SYNC_POLL = int(os.getenv('NETBOX_SYNC_POLL', '60'))

    HC_PING_SYNC = os.getenv('HC_PING_SYNC', '')

    def _netbox_sync_loop():
        # 毎分 Proxmox の構成指紋を見て、変化した時だけ同期。30分に1回はフル照合。
        # 各周回の成功を Healthchecks に ping（止まると Discord に通知が飛ぶ）
        import urllib.request as _ur
        time.sleep(90)
        last_fp = None
        tick = 0
        while True:
            try:
                fp, guests = netbox_sync.fingerprint()
                if fp != last_fp or tick % 30 == 0:
                    netbox_sync.run(guests)
                    last_fp = fp
                if HC_PING_SYNC:
                    try:
                        _ur.urlopen(HC_PING_SYNC, timeout=5).read()
                    except Exception:
                        pass
            except Exception as e:
                logger.error(f'netbox-sync loop: {e}')
            tick += 1
            time.sleep(NETBOX_SYNC_POLL)

    threading.Thread(target=_netbox_sync_loop, daemon=True).start()
    logger.info(f'NetBox auto-sync enabled (poll={NETBOX_SYNC_POLL}s, change-driven)')


# --- Topology Cache ---
class TopologyCache:
    def __init__(self, client, ttl=30):
        self.client = client
        self.ttl = ttl
        self._cache = {}       # key -> topology data
        self._timestamps = {}  # key -> last update time
        self._locks = {}       # key -> threading.Lock
        self._updating = {}    # key -> bool
        self._global_lock = threading.Lock()

    def _get_lock(self, key):
        with self._global_lock:
            if key not in self._locks:
                self._locks[key] = threading.Lock()
                self._updating[key] = False
            return self._locks[key]

    def _cache_key(self, opts):
        return ":".join(f"{k}={opts[k]}" for k in sorted(opts))

    def _build(self, opts, skip_agent=False):
        analyzer = TopologyAnalyzer(self.client)
        return analyzer.analyze_topology(skip_agent=skip_agent, **opts)

    def get(self, opts):
        key = self._cache_key(opts)
        now = time.time()

        # キャッシュが有効ならそのまま返す
        if key in self._cache and (now - self._timestamps.get(key, 0)) < self.ttl:
            return self._cache[key]

        # キャッシュはあるがTTL切れ → キャッシュを返しつつバックグラウンド更新
        if key in self._cache:
            self._trigger_background_update(key, opts)
            return self._cache[key]

        # キャッシュなし（初回） → Agent抜きで高速取得して返し、フル版をバックグラウンド更新
        try:
            data = self._build(opts, skip_agent=True)
            self._cache[key] = data
            self._timestamps[key] = now
            logger.info(f"Cache populated (fast, no agent): {key}")
        except Exception as e:
            logger.error(f"Failed to build topology: {e}")
            raise

        # Agent付きフル版をバックグラウンドで取得
        self._trigger_background_update(key, opts)
        return data

    def _trigger_background_update(self, key, opts):
        lock = self._get_lock(key)
        with lock:
            if self._updating.get(key):
                return
            self._updating[key] = True

        def update():
            try:
                data = self._build(opts, skip_agent=False)
                self._cache[key] = data
                self._timestamps[key] = time.time()
                logger.info(f"Cache updated (full): {key}")
            except Exception as e:
                logger.error(f"Background cache update failed: {e}")
            finally:
                with lock:
                    self._updating[key] = False

        thread = threading.Thread(target=update, daemon=True)
        thread.start()

    def invalidate(self):
        self._cache.clear()
        self._timestamps.clear()


topology_cache = TopologyCache(proxmox_client, ttl=CACHE_TTL) if proxmox_client else None

DEFAULT_OPTS = {
    'hide_stopped': True,
    'hide_hosts_edges': True,
    'hide_physical_node': False,
    'show_interfaces': True,
    'show_pci': True,
}

# Gunicorn起動時にキャッシュをウォームアップ
def warmup_cache():
    if topology_cache:
        logger.info("Warming up topology cache...")
        try:
            topology_cache.get(dict(DEFAULT_OPTS))
            logger.info("Cache warmup complete")
        except Exception as e:
            logger.error(f"Cache warmup failed: {e}")

warmup_thread = threading.Thread(target=warmup_cache, daemon=True)
warmup_thread.start()


@app.route('/api/netbox-sync', methods=['GET', 'POST'])
def netbox_sync_route():
    """GET: 直近の同期結果 / POST: 今すぐ同期を実行"""
    if not netbox_sync:
        return jsonify({'error': 'netbox sync not configured'}), 500
    if request.method == 'POST':
        return jsonify(netbox_sync.run())
    return jsonify(netbox_sync.last or {'status': 'まだ実行されていない（起動90秒後に初回実行）'})


@app.route('/api/health', methods=['GET'])
def health_check():
    return jsonify({
        'status': 'healthy',
        'proxmox_configured': proxmox_client is not None
    })


@app.route('/api/topology', methods=['GET'])
def get_topology():
    if not proxmox_client or not topology_cache:
        return jsonify({'error': 'Proxmox client not configured'}), 500

    try:
        def flag(name):
            return request.args.get(name, str(DEFAULT_OPTS[name]).lower()).lower() == 'true'

        opts = {name: flag(name) for name in DEFAULT_OPTS}
        topology = topology_cache.get(opts)
        logger.info(f"Topology served: {topology['summary']}")
        return jsonify(topology)

    except Exception as e:
        logger.error(f"Failed to generate topology: {e}", exc_info=True)
        return jsonify({'error': str(e)}), 500


@app.route('/api/topology/unified', methods=['GET'])
def get_unified_topology():
    """NetBox(物理) と Proxmox(仮想) を統合した Shumoku NetworkGraph を返す。
    Shumoku のプラグインがこのURLを叩けば、貼り替え無しで最新が反映される。"""
    if not proxmox_client:
        return jsonify({'error': 'Proxmox client not configured'}), 500
    if not netbox_client:
        return jsonify({'error': 'NetBox not configured (NETBOX_URL / NETBOX_TOKEN)'}), 500
    try:
        builder = UnifiedGraphBuilder(netbox_client, TopologyAnalyzer(proxmox_client))
        graph = builder.build(hide_stopped=True, hide_hosts_edges=True,
                              hide_physical_node=True, skip_agent=True,
                              show_interfaces=True, show_pci=True)
        logger.info(f"Unified graph: nodes={len(graph['nodes'])} links={len(graph['links'])}")
        return jsonify(graph)
    except Exception as e:
        logger.error(f"Failed to build unified graph: {e}", exc_info=True)
        return jsonify({'error': str(e)}), 500


@app.route('/api/metrics/links', methods=['GET'])
def get_link_metrics():
    """統合トポロジのリンクごとの利用率。Shumoku プラグインがこれを
    pollMetrics() でそのまま返す。キーは /api/topology/unified と同じ link id。"""
    if not proxmox_client:
        return jsonify({'error': 'Proxmox client not configured'}), 500
    try:
        builder = UnifiedGraphBuilder(netbox_client, TopologyAnalyzer(proxmox_client))
        graph = builder.build(hide_stopped=True, hide_hosts_edges=True,
                              hide_physical_node=True, skip_agent=True,
                              show_interfaces=True, show_pci=True)
        metrics = build_link_metrics(proxmox_client, PVE_NODE_NAME, builder.link_owner,
                                     graph.get('links'), zabbix_client)
        up = sum(1 for m in metrics.values() if m.get('status') == 'up')
        logger.info(f"Link metrics: {up}/{len(metrics)} up")
        return jsonify({'links': metrics, 'nodes': {}})
    except Exception as e:
        logger.error(f"Failed to build link metrics: {e}", exc_info=True)
        return jsonify({'error': str(e)}), 500


@app.route('/api/summary', methods=['GET'])
def get_summary():
    """Homarr の Custom API ウィジェット用の集約サマリ。
    トークン類を Homarr 側に置かずに済むよう、ここで全部集約して無認証で返す。
    値は Zabbix(30s収集) と Proxmox のみで軽量（netstat/rrddata は叩かない）。"""
    def mbps(v):
        return round((v or 0) / 1e6, 2)
    out = {
        'wan': {'inMbps': None, 'outMbps': None},
        'lanTrunk': {'inMbps': None, 'outMbps': None},
        'vmTrunk': {'inMbps': None, 'outMbps': None},
        'vlan8': {'inMbps': None, 'outMbps': None},
        'zabbix': {'problems': -1},
        'wifi': {'clients': 0, 'ssids': {}},
        'guests': {'running': 0, 'total': 0, 'label': '?'},
    }
    if zabbix_client:
        try:
            st = zabbix_client.interface_stats()
            for key, (h, i) in (('wan', ('vyos', 'eth2')), ('lanTrunk', ('vyos', 'eth1')),
                                ('vmTrunk', ('vyos', 'eth0')), ('vlan8', ('gfo', 'vlan8'))):
                rec = st.get((h, i)) or {}
                out[key] = {'inMbps': mbps(rec.get('in')), 'outMbps': mbps(rec.get('out'))}
            out['zabbix']['problems'] = zabbix_client.problem_count()
            ssids = zabbix_client.ssid_clients()
            out['wifi'] = {'clients': sum(ssids.values()), 'ssids': ssids}
        except Exception as e:
            logger.warning(f"summary zabbix failed: {e}")
    if proxmox_client:
        try:
            vms = proxmox_client.get_vms(PVE_NODE_NAME)
            run = sum(1 for v in vms if v.get('status') == 'running')
            out['guests'] = {'running': run, 'total': len(vms), 'label': f"{run}/{len(vms)}"}
        except Exception as e:
            logger.warning(f"summary guests failed: {e}")
    return jsonify(out)


@app.route('/api/akvorado', methods=['GET'])
def get_akvorado():
    """akvorado(NetFlow)の集約を Homarr 用に返す。国別・AS別の内訳を
    国旗絵文字・%・色まで整形済みで返す（Homarr の customJsx は data を map するだけ）。
    akvorado console は CT104 の traefik(8081)経由・認証なしだが VLAN8 内で backend が中継。"""
    import requests as rq
    import datetime
    if not AKVORADO_URL:
        return jsonify({'error': 'akvorado not configured'}), 500
    base = f'{AKVORADO_URL}/api/v0/console'
    PALETTE = ['blue', 'teal', 'grape', 'orange', 'cyan', 'pink', 'lime', 'indigo']
    HEX = {'blue': '#228be6', 'teal': '#12b886', 'grape': '#be4bdb', 'orange': '#fd7e14',
           'cyan': '#15aabf', 'pink': '#e64980', 'lime': '#82c91e', 'indigo': '#4c6ef5'}

    def flag(code):
        c = (code or '').strip().upper()
        if len(c) != 2 or not c.isalpha():
            return '🏳️'
        return ''.join(chr(0x1F1E6 + ord(ch) - ord('A')) for ch in c)

    def fmt_mbps(v):
        if v >= 1000:
            return f'{v/1000:.1f} Gbps'
        if v >= 1:
            return f'{v:.1f} Mbps'
        return f'{v*1000:.0f} kbps'

    def graph(dim):
        now = datetime.datetime.now(datetime.timezone.utc)
        start = now - datetime.timedelta(minutes=5)
        body = {'start': start.strftime('%Y-%m-%dT%H:%M:%SZ'),
                'end': now.strftime('%Y-%m-%dT%H:%M:%SZ'),
                'points': 20, 'dimensions': [dim], 'limit': 6,
                'filter': '', 'units': 'l3bps'}
        g = rq.post(f'{base}/graph/line', json=body, timeout=15).json()
        rows = g.get('rows') or []
        avg = g.get('average') or []
        items = []
        for i, row in enumerate(rows):
            label = row[0] if isinstance(row, list) else str(row)
            items.append({'label': label, 'bps': float(avg[i]) if i < len(avg) else 0.0})
        return items

    out = {'flowRate': None, 'flowRateLabel': '-', 'exporters': [], 'exporterCount': 0,
           'topTalkers': [], 'countries': [], 'asns': [], 'totalMbpsLabel': '-',
           'countryDonut': [], 'asDonut': [], 'topCountryLabel': '-', 'topAsLabel': '-'}
    try:
        r = rq.get(f'{base}/widget/flow-rate', timeout=8).json()
        out['flowRate'] = round(r.get('rate', 0), 1)
        out['flowRateLabel'] = f"{out['flowRate']} flows/s"
    except Exception as e:
        logger.warning(f'akvorado flow-rate: {e}')
    try:
        ex = rq.get(f'{base}/widget/exporters', timeout=8).json().get('exporters', [])
        out['exporters'] = ex
        out['exporterCount'] = len(ex)
    except Exception as e:
        logger.warning(f'akvorado exporters: {e}')

    # top talkers（既存の table ウィジェット用に維持）
    try:
        for i, it in enumerate(graph('SrcAddr')):
            out['topTalkers'].append({'src': it['label'], 'mbps': round(it['bps'] / 1e6, 2)})
        out['topTalkers'].sort(key=lambda t: t['mbps'], reverse=True)
    except Exception as e:
        logger.warning(f'akvorado talkers: {e}')

    # 宛先 国別
    try:
        items = graph('DstCountry')
        total = sum(x['bps'] for x in items) or 1
        out['totalMbpsLabel'] = fmt_mbps(total / 1e6)
        items.sort(key=lambda x: x['bps'], reverse=True)
        for i, x in enumerate(items[:6]):
            code = x['label'] if x['label'] else '??'
            out['countries'].append({
                'code': code, 'flag': flag(code),
                'name': code if code != '??' else '不明',
                'pct': round(x['bps'] / total * 100),
                'mbpsLabel': fmt_mbps(x['bps'] / 1e6),
                'color': PALETTE[i % len(PALETTE)]})
        for i, c in enumerate(out['countries']):
            out['countryDonut'].append({'name': c['code'], 'value': max(c['pct'], 0.5),
                                        'color': HEX.get(c['color'], '#868e96')})
        if out['countries']:
            top = out['countries'][0]
            out['topCountryLabel'] = f"{top['flag']} {top['pct']}%"
    except Exception as e:
        logger.warning(f'akvorado country: {e}')

    # 宛先 AS別
    try:
        items = graph('DstAS')
        total = sum(x['bps'] for x in items) or 1
        items.sort(key=lambda x: x['bps'], reverse=True)
        for i, x in enumerate(items[:6]):
            raw = x['label']  # "4718: Cyber Kansai Project" 形式
            if ':' in raw:
                asn, name = raw.split(':', 1)
                asn, name = asn.strip(), name.strip()
            else:
                asn, name = raw, ''
            if asn in ('0', ''):
                asn, name = '—', (name or 'ローカル/不明')
            out['asns'].append({
                'asn': f'AS{asn}' if asn.isdigit() else asn,
                'name': name or raw,
                'pct': round(x['bps'] / total * 100),
                'mbpsLabel': fmt_mbps(x['bps'] / 1e6),
                'color': PALETTE[i % len(PALETTE)]})
        for i, a in enumerate(out['asns']):
            out['asDonut'].append({'name': a['asn'], 'value': max(a['pct'], 0.5),
                                   'color': HEX.get(a['color'], '#868e96')})
        if out['asns']:
            out['topAsLabel'] = f"{out['asns'][0]['pct']}%"
    except Exception as e:
        logger.warning(f'akvorado asn: {e}')

    return jsonify(out)


@app.route('/api/logs', methods=['GET'])
def get_logs():
    """VictoriaLogs の集約を Homarr 用に返す（直近1時間）。
    ndjson を行ごとにパースする。VictoriaLogs は認証なしだが VLAN8 内で backend が中継。"""
    import requests as rq, time as _t
    if not VLOGS_URL:
        return jsonify({'error': 'VictoriaLogs not configured'}), 500

    def query(q):
        r = rq.get(f'{VLOGS_URL}/select/logsql/query', params={'query': q}, timeout=15)
        rows = []
        for line in r.text.splitlines():
            line = line.strip()
            if line:
                try:
                    rows.append(__import__('json').loads(line))
                except Exception:
                    pass
        return rows

    out = {'total': 0, 'errors': 0, 'warnings': 0, 'info': 0,
           'sparkline': [], 'topApps': [], 'topHosts': [], 'silent': []}
    try:
        # severity 別（0-3=error, 4=warning, 5-7=info）
        for row in query('_time:1h | stats by (severity) count() rows'):
            sev = row.get('severity', '')
            n = int(row.get('rows', 0) or 0)
            out['total'] += n
            try:
                sv = int(sev)
            except (TypeError, ValueError):
                sv = 6
            if sv <= 3:
                out['errors'] += n
            elif sv == 4:
                out['warnings'] += n
            else:
                out['info'] += n
    except Exception as e:
        logger.warning(f'vlogs severity: {e}')
    # Aruba AP は RFC3164 ヘッダに年(2026)を含むため hostname が "2026" に誤パースされ、
    # app_name に AP の IP が入る。表示前に正規化する。
    AP_OF = {'172.31.255.20': 'AP-505-1', '172.31.255.21': 'AP-505-2'}
    try:
        for row in query('_time:1h | stats by (app_name) count() rows | sort by (rows desc) | limit 5'):
            raw = row.get('app_name') or '(なし)'
            out['topApps'].append({'name': AP_OF.get(raw, raw),
                                   'count': int(row.get('rows', 0) or 0)})
    except Exception as e:
        logger.warning(f'vlogs apps: {e}')
    ap_counts = {}
    try:
        for row in query('_time:1h hostname:2026 | stats by (app_name) count() rows'):
            name = AP_OF.get(row.get('app_name') or '', None)
            if name:
                ap_counts[name] = ap_counts.get(name, 0) + int(row.get('rows', 0) or 0)
    except Exception as e:
        logger.warning(f'vlogs ap breakdown: {e}')
    host_counts = {}
    try:
        for row in query('_time:1h | stats by (hostname) count() rows'):
            h = row.get('hostname') or '(なし)'
            if h == '2026':
                continue  # AP は ap_counts で個別計上
            host_counts[h] = host_counts.get(h, 0) + int(row.get('rows', 0) or 0)
    except Exception as e:
        logger.warning(f'vlogs hosts: {e}')
    merged = dict(host_counts)
    # 移行期は旧形式(hostname=2026)と新形式(リレーで AP-505-x に正規化済み)が
    # 1時間窓に混在するので、上書きではなく合算する
    for k, v in ap_counts.items():
        merged[k] = merged.get(k, 0) + v
    out['topHosts'] = [{'name': k, 'count': v} for k, v in
                       sorted(merged.items(), key=lambda kv: kv[1], reverse=True)[:5]]
    # 無音検知: 常時喋っているはずの送信元が直近1時間で0件なら警告。
    # SW01 はイベント時のみ発言するので対象外。
    EXPECTED = ['vyos', 'AP-505-1', 'AP-505-2']
    out['silent'] = [name for name in EXPECTED if not merged.get(name)]
    try:
        now = int(_t.time()); start = now - 3600
        r = rq.get(f'{VLOGS_URL}/select/logsql/hits',
                   params={'query': '*', 'start': start, 'end': now, 'step': '5m'}, timeout=15).json()
        vals = (r.get('hits') or [{}])[0].get('values') or []
        out['sparkline'] = [int(v) for v in vals]
    except Exception as e:
        logger.warning(f'vlogs hits: {e}')
    return jsonify(out)


@app.route('/api/uptime', methods=['GET'])
def get_uptime():
    """Kener の死活監視結果を Homarr の statusIndicator 用に整形して返す。
    Kener の API キーは backend が持ち、Homarr には置かない。
    キーはタグのハイフンをアンダースコアにする（jsonPath でドット参照するため）。"""
    if not (KENER_URL and KENER_API_KEY):
        return jsonify({'error': 'Kener not configured'}), 500
    import requests as rq
    from concurrent.futures import ThreadPoolExecutor, as_completed
    H = {'Authorization': f'Bearer {KENER_API_KEY}'}
    try:
        mons = rq.get(f'{KENER_URL}/api/v4/monitors', headers=H, timeout=15).json()['monitors']
        tags = [m['tag'] for m in mons if m.get('status') == 'ACTIVE']
        # 直近の完了した分バケットを見る
        ts = (int(time.time()) // 60) * 60 - 60

        def one(tag):
            try:
                r = rq.get(f'{KENER_URL}/api/v4/monitors/{tag}/data/{ts}',
                           headers=H, timeout=10).json()
                d = r.get('data') or {}
                return tag, d.get('status') or 'NO_DATA', d.get('latency')
            except Exception:
                return tag, 'ERROR', None

        monitors, latency = {}, {}
        with ThreadPoolExecutor(max_workers=8) as ex:
            for f in as_completed([ex.submit(one, t) for t in tags]):
                tag, st, lat = f.result()
                key = tag.replace('-', '_')
                monitors[key] = st
                if lat is not None:
                    latency[key] = lat
        up = sum(1 for v in monitors.values() if v == 'UP')
        return jsonify({'monitors': monitors, 'latency': latency,
                        'summary': {'up': up, 'total': len(monitors),
                                    'label': f'{up}/{len(monitors)}'}})
    except Exception as e:
        logger.error(f'uptime failed: {e}', exc_info=True)
        return jsonify({'error': str(e)}), 500


@app.route('/api/ipam', methods=['GET'])
def get_ipam():
    """Homarr の IP 台帳ウィジェット用。NetBox（台帳の正）をそのまま整形して返す。
    NetBox のトークンは backend が持ち、Homarr には置かない。"""
    if not netbox_client:
        return jsonify({'error': 'NetBox not configured'}), 500
    import ipaddress
    try:
        raw_ips = netbox_client.get_ip_addresses()
        raw_pfx = netbox_client.get_prefixes()

        addresses = []
        for ip in raw_ips:
            addr = (ip.get('address') or '').split('/')[0]
            ao = ip.get('assigned_object') or {}
            host = ((ao.get('device') or {}).get('name')
                    or (ao.get('virtual_machine') or {}).get('name') or '')
            addresses.append({'ip': addr, 'host': host,
                              'desc': ip.get('description') or '',
                              '_sort': ipaddress.ip_address(addr) if addr else None})
        addresses.sort(key=lambda a: (a['_sort'].version, int(a['_sort'])) if a['_sort'] else (9, 0))
        for a in addresses:
            a.pop('_sort', None)

        util = {}
        pfx_rows = []
        for p in raw_pfx:
            try:
                net = ipaddress.ip_network(p['prefix'])
            except ValueError:
                continue
            if net.version != 4:
                continue
            used = sum(1 for a in addresses
                       if a['ip'] and ipaddress.ip_address(a['ip']) in net)
            size = max(net.num_addresses - 2, 1)
            vlan = (p.get('vlan') or {}).get('vid')
            desc = p.get('description') or ''
            key = f"vlan{vlan}" if vlan else ('wan' if 'WAN' in desc else f"p{p['id']}")
            util[key] = {'used': used, 'size': size,
                         'label': f"{p['prefix']}" + (f" (VLAN{vlan})" if vlan else ''),
                         'pct': round(used / size * 100, 1)}
            pfx_rows.append({'prefix': p['prefix'], 'desc': desc,
                             'used': f"{used}/{size}"})
        return jsonify({'addresses': addresses, 'prefixes': pfx_rows,
                        'util': util, 'count': len(addresses)})
    except Exception as e:
        logger.error(f"ipam failed: {e}", exc_info=True)
        return jsonify({'error': str(e)}), 500


@app.route('/api/nodes', methods=['GET'])
def get_nodes():
    if not proxmox_client:
        return jsonify({'error': 'Proxmox client not configured'}), 500
    try:
        return jsonify(proxmox_client.get_nodes())
    except Exception as e:
        logger.error(f"Failed to get nodes: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/nodes/<node>/network', methods=['GET'])
def get_node_network(node):
    if not proxmox_client:
        return jsonify({'error': 'Proxmox client not configured'}), 500
    try:
        return jsonify(proxmox_client.get_node_network(node))
    except Exception as e:
        logger.error(f"Failed to get network for node {node}: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/nodes/<node>/vms', methods=['GET'])
def get_node_vms(node):
    if not proxmox_client:
        return jsonify({'error': 'Proxmox client not configured'}), 500
    try:
        return jsonify(proxmox_client.get_vms(node))
    except Exception as e:
        logger.error(f"Failed to get VMs for node {node}: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/config', methods=['GET'])
def get_config():
    return jsonify({
        'proxmox_host': PROXMOX_HOST,
        'verify_ssl': VERIFY_SSL,
        'configured': proxmox_client is not None
    })


if __name__ == '__main__':
    port = int(os.getenv('PORT', 5000))
    debug = os.getenv('DEBUG', 'false').lower() == 'true'
    logger.info(f"Starting Flask server on port {port}")
    app.run(host='0.0.0.0', port=port, debug=debug)
