import logging
from typing import Dict, List, Optional

import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
logger = logging.getLogger(__name__)


class NetBoxClient:
    """NetBox の DCIM/IPAM を読むだけの最小クライアント"""

    def __init__(self, url: str, token: str, verify_ssl: bool = False):
        self.url = url.rstrip('/')
        self.verify_ssl = verify_ssl
        self.headers = {
            'Authorization': f'Bearer {token}',
            'Accept': 'application/json',
        }

    def _get(self, endpoint: str, params: Optional[Dict] = None) -> List[Dict]:
        p = {'limit': 300}
        p.update(params or {})
        try:
            r = requests.get(f"{self.url}/api{endpoint}", headers=self.headers,
                             params=p, verify=self.verify_ssl, timeout=20)
            r.raise_for_status()
            return r.json().get('results', [])
        except requests.exceptions.RequestException as e:
            logger.warning(f"NetBox request failed ({endpoint}): {e}")
            return []

    def get_devices(self) -> List[Dict]:
        return self._get('/dcim/devices/')

    def get_cables(self) -> List[Dict]:
        return self._get('/dcim/cables/')

    def get_ip_addresses(self) -> List[Dict]:
        return self._get('/ipam/ip-addresses/')

    def get_prefixes(self) -> List[Dict]:
        return self._get('/ipam/prefixes/')

    def available(self) -> bool:
        try:
            r = requests.get(f"{self.url}/api/status/", headers=self.headers,
                             verify=self.verify_ssl, timeout=8)
            return r.status_code == 200
        except requests.exceptions.RequestException:
            return False
