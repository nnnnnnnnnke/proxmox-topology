"""Zabbix 7.0 の JSON-RPC を読むだけの最小クライアント。

インターフェース名は item の name から取る。gfo の Zabbix は item key が
`net.if.in[ifHCInOctets.4]` のように ifIndex 方式で、キーからは IF 名が分からないため。
  vyos     : "Interface [eth2][WAN]: Bits received"      -> eth2
  FS-s3100 : "Interface Xs0/1: Bits received"            -> Xs0/1
  IAP505   : "Interface BR0(): Bits received"            -> BR0
"""
import logging
import re

import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
logger = logging.getLogger(__name__)

# "Interface [eth2][WAN]: ..." / "Interface Xs0/1: ..." / "Interface BR0(): ..."
_IFNAME_RE = re.compile(r'Interface\s*\[?([^\]\[:(]+)')

# 32bit ifSpeed は 10G で飽和する。0 は速度不明。どちらも信用しない。
_BOGUS_SPEEDS = {0, 4294967295}


class ZabbixClient:
    def __init__(self, url: str, token: str, verify_ssl: bool = False):
        self.url = url
        self.token = token
        self.verify_ssl = verify_ssl

    def _call(self, method: str, params: dict, timeout: int = 25):
        payload = {"jsonrpc": "2.0", "method": method, "params": params, "id": 1}
        r = requests.post(self.url, json=payload, verify=self.verify_ssl, timeout=timeout,
                          headers={"Content-Type": "application/json-rpc",
                                   "Authorization": f"Bearer {self.token}"})
        r.raise_for_status()
        body = r.json()
        if "error" in body:
            raise RuntimeError(f"Zabbix API error: {body['error']}")
        return body.get("result", [])

    def available(self) -> bool:
        try:
            self._call("apiinfo.version", {}, timeout=8)
            return True
        except Exception as e:
            logger.warning(f"Zabbix unavailable: {e}")
            return False

    def problem_count(self) -> int:
        """未解決の障害イベント数（サプレス除く）"""
        try:
            r = self._call("problem.get", {"output": ["eventid"], "suppressed": False})
            return len(r)
        except Exception as e:
            logger.warning(f"problem.get failed: {e}")
            return -1

    def ssid_clients(self) -> dict:
        """{SSID名: クライアント数}。Aruba VC の aruba.ssid[clients.num.*] から"""
        try:
            items = self._call("item.get", {
                "output": ["name", "key_", "lastvalue"],
                "search": {"key_": "aruba.ssid[clients.num."},
                "filter": {"status": "0"},
            })
        except Exception as e:
            logger.warning(f"ssid clients failed: {e}")
            return {}
        out = {}
        for it in items:
            k = it.get("key_") or ""
            ssid = k[len("aruba.ssid[clients.num."):-1]
            try:
                out[ssid] = int(float(it.get("lastvalue") or 0))
            except (TypeError, ValueError):
                pass
        return out

    def interface_stats(self) -> dict:
        """{(zabbix_host, ifname): {"in":bps,"out":bps,"speed":bps,"clock":epoch}}"""
        try:
            hosts = self._call("host.get", {"output": ["hostid", "host"]})
        except Exception as e:
            logger.warning(f"Zabbix host.get failed: {e}")
            return {}
        host_of = {h["hostid"]: h["host"] for h in hosts}

        try:
            items = self._call("item.get", {
                "output": ["hostid", "name", "key_", "lastvalue", "lastclock"],
                "search": {"key_": ["net.if.in[", "net.if.out[", "net.if.speed["]},
                "searchByAny": True,
                "filter": {"status": "0", "state": "0"},
            }, timeout=40)
        except Exception as e:
            logger.warning(f"Zabbix item.get failed: {e}")
            return {}

        out = {}
        for it in items:
            host = host_of.get(it.get("hostid"))
            m = _IFNAME_RE.search(it.get("name") or "")
            if not host or not m:
                continue
            key = (host, m.group(1).strip())
            rec = out.setdefault(key, {})
            try:
                val = float(it.get("lastvalue") or 0)
            except (TypeError, ValueError):
                continue
            k = it.get("key_") or ""
            if k.startswith("net.if.in["):
                rec["in"] = val
                rec["clock"] = int(it.get("lastclock") or 0)
            elif k.startswith("net.if.out["):
                rec["out"] = val
                rec.setdefault("clock", int(it.get("lastclock") or 0))
            elif k.startswith("net.if.speed["):
                rec["speed"] = None if int(val) in _BOGUS_SPEEDS else val
        return out
