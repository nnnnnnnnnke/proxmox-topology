"""NetBox(物理/台帳) と Proxmox(仮想/ライブ) を Shumoku の NetworkGraph に統合する。

継ぎ目は PCI パススルー。NetBox が「gfo の Te0/1 / Te0/2」として持つ SFP+ ポートの
実体は Intel X710 で、VM100 vyos にパススルーされている。したがって

    Internet -- crs305-01 --cable-- X710#2 ==passthrough==> vyos eth2 (WAN)
                SW01      --cable-- X710#1 ==passthrough==> vyos eth1 (LAN-TRUNK)
                vyos eth0 -- vmbr0(trunk) -- 各ゲスト

という鎖で物理と仮想がつながる。ホスト側PCIアドレスとゲスト側PCIアドレスは
別物なので、対応は PCI_JOIN に明示する（MAC 下1桁で実機照合すること）。
"""
import logging
import os
import re

logger = logging.getLogger(__name__)

# ホスト側PCIスロット -> (NetBoxデバイス, NetBoxインターフェース, ゲスト側IF, 用途)
PCI_JOIN = {
    "0000:02:00.0": ("gfo", "Te0/2", "eth1", "LAN-TRUNK vlan1/4/8"),
    "0000:02:00.1": ("gfo", "Te0/1", "eth2", "WAN 210.156.3.8/28"),
}
PVE_HOST = os.getenv('PVE_HOST_NAME', 'gfo')
WAN_GATEWAY = os.getenv('WAN_GATEWAY', '210.156.3.1')
# 上流は AS4718 を経由してインターネットへ出る
WAN_UPSTREAM_AS = os.getenv('WAN_UPSTREAM_AS', 'AS4718')

ROLE_TYPE = {"Switch": "l2-switch", "Wireless AP": "access-point",
             "Virtualization Host": "server", "Router": "router"}

# ⚠ 縦位置は node.rank ではなく spec.type から決まる tier で決まる（実測で確定）。
#   internet 0 / vpn 10 / firewall 15 / router 20 / l3-switch 30 /
#   l2-switch 40 / access-point 50 / generic 60 / server 70
#   tier は「インターネットからの論理的な深さ」を表すので、それに沿った type を選ぶ。
#   rank は無視されるので付けない。
TYPE = {
    "internet": "internet",       # 0  Internet / AS4718
    "router": "router",           # 20 vyos-router
    "switch": "l2-switch",        # 40 SW01 / vmbr0 / VLAN
    "ap": "access-point",         # 50 AP-505
    "guest": "server",            # 70 ゲスト
}


def _node(nid, lines, dtype, parent=None, location=None):
    n = {
        "id": nid,
        "label": lines,
        "shape": "rounded",
        "spec": {"kind": "hardware", "type": dtype},
    }
    if parent:
        n["parent"] = parent
    if location:
        # composite レイアウトエンジンは metadata.location か parent を持つノードが
        # 5割以上ないと起動せず、粗い flat-tree にフォールバックする
        n["metadata"] = {"location": location}
    return n


class UnifiedGraphBuilder:
    def __init__(self, netbox_client, topology_analyzer):
        self.nb = netbox_client
        self.analyzer = topology_analyzer

    def build(self, **pve_opts) -> dict:
        pve = self.analyzer.analyze_topology(**pve_opts)
        devices = {d["name"]: d for d in (self.nb.get_devices() if self.nb else [])}
        cables = self.nb.get_cables() if self.nb else []
        prefixes = self.nb.get_prefixes() if self.nb else []

        pnodes = {n["id"]: n for n in pve["nodes"]}
        by_type = lambda t: [n for n in pve["nodes"] if n.get("type") == t]  # noqa: E731
        bridges = by_type("bridge")  # 物理NICは図に出さない
        hostvlans, pcis = by_type("host_vlan"), by_type("pci_device")
        vlan_nodes = by_type("vlan")
        guests = [n for n in pve["nodes"] if n.get("type") in ("vm", "container")]

        guest_parent, vlan_parent, nic_bridge, hv_bridge, pci_vm = {}, {}, {}, {}, {}
        guest_edges = {}  # guest_id -> [(interface, target)] 複数NIC対応
        for e in pve["edges"]:
            t = e["type"]
            if t == "network_connection":
                guest_parent.setdefault(e["source"], e["target"])
                guest_edges.setdefault(e["source"], []).append(
                    (e.get("interface") or "", e["target"]))
            elif t == "vlan_connection":
                vlan_parent[e["source"]] = e["target"]
            elif t == "bridge_port":
                nic_bridge[e["source"]] = e["target"]
            elif t == "host_vlan_connection":
                hv_bridge[e["source"]] = e["target"]
            elif t == "pci_passthrough":
                pci_vm[e["target"]] = e["source"]

        vid_of = {v["id"]: str(v.get("vlan_id", "")) for v in vlan_nodes}

        # ---- WAN 経路の特定（PCI_JOIN の用途に WAN を含むスロットから逆引き） ----
        wan_slot = next((s for s, j in PCI_JOIN.items() if "WAN" in j[3]), None)
        wan_iface = PCI_JOIN.get(wan_slot, ("", "", "", ""))[1]
        wan_pfx = next((p["prefix"] for p in prefixes
                        if not p.get("vlan") and "WAN" in (p.get("description") or "")), "")
        wan_devices = set()
        for c in cables:
            ends = self._cable_ends(c)
            if not ends:
                continue
            (an, ai), (bn, bi) = ends
            for near, far in (((an, ai), bn), ((bn, bi), an)):
                if near == (PVE_HOST, wan_iface):
                    wan_devices.add(far)

        nodes, links = [], []
        link_owner = {}  # link_id -> {"vmid":..,"kind":..} メトリクス取得用
        # X710 はノード化しないので pid_of は不要

        # ---- サブグラフ ----
        # 箱の縦バンドは buildGroupPlans の rank = minDepth(members)
        # = 「ルートからの BFS ホップ数の最小値」で決まる（tier ではない）。
        #   Internet=0 → vyos-router=1 → vmbr0=2
        # ルータを専用箱に隔離すると netpath(SW01/AP) の最小深さが 1→2 に上がり、
        # vms(2) と同じバンドに入って左右に並ぶ。左右順は desiredX 同点時の
        # 幅タイブレークで「狭い netpath が左・巨大な vms が右」に決まる。
        # ⚠ composite エンジンには回転が無いので direction:LR は効かない（実測）。
        # ⚠ サブグラフが1つでもあると、どの箱にも属さないノードは描画から消える。
        WAN_BOX, EDGE_BOX, NET_BOX, VM_BOX = "wan", "edge", "netpath", "vms"
        subgraphs = [
            {"id": WAN_BOX, "label": f"WAN / 上流（{wan_pfx or '-'}）",
             "style": {"fill": "#2a1a12", "stroke": "#f97316", "strokeWidth": 3}},
            {"id": EDGE_BOX, "label": "エッジルータ",
             "style": {"fill": "#1b2a1b", "stroke": "#a3e635", "strokeWidth": 2}},
            {"id": NET_BOX, "label": "会場ネットワーク（SW → AP）",
             "style": {"fill": "#12212e", "stroke": "#38bdf8", "strokeWidth": 2}},
            {"id": VM_BOX, "label": f"{PVE_HOST} — Proxmox VM / LXC（ライブ）",
             "style": {"fill": "#1a2332", "stroke": "#4ade80", "strokeWidth": 2}},
        ]

        # ---- インターネット（上流をまとめて tier 0 に） ----
        # crs305-01（上流SW）と X710（パススルー）は独立ノードにしない。
        # tier は type で決まるため、switch(40)/generic(60) にすると
        # ルータ(20)より下に落ちて「Internet→ルータ→SW→AP」の流れが壊れる。
        # 情報はリンクのラベルとして保持する。
        wan_note = " / ".join(sorted(wan_devices)) if wan_devices else ""
        if wan_devices:
            inet = ["<b>Internet</b>", f"<b>{WAN_UPSTREAM_AS}</b>"]
            if wan_pfx:
                inet.append(wan_pfx)
            inet.append(f"GW {WAN_GATEWAY}")
            if wan_note:
                inet.append(f"上流SW: {wan_note}")
            nodes.append(_node("internet", inet, TYPE["internet"], WAN_BOX, location="WAN"))

        for name, d in sorted(devices.items()):
            if name == PVE_HOST or name in wan_devices:
                continue  # ホストと上流SWはノードにしない
            lines = [f"<b>{name}</b>"]
            ip = (d.get("primary_ip4") or {}).get("address", "")
            if ip:
                lines.append(ip.split("/")[0])
            role = (d.get("role") or {}).get("name", "")
            nodes.append(_node(name, lines, ROLE_TYPE.get(role, "generic"),
                               NET_BOX, location="会場"))

        # ---- ブリッジ / ホストVLAN ----
        # X710・物理NIC はノードにしない（tier が合わず流れを壊すため）
        for b in bridges:
            kind = "VLAN-aware bridge" if b.get("vlan_aware") else "bridge"
            nodes.append(_node(b["label"], [f"<b>{b['label']}</b>", kind],
                               TYPE["switch"], VM_BOX, location="gfo"))
        for hv in hostvlans:
            nodes.append(_node(f"host-{hv['label']}",
                               [f"<b>{hv['label']}</b>（ホスト管理IF）", hv.get("cidr", "")],
                               TYPE["switch"], VM_BOX, location="gfo"))

        # ---- VLAN 中継ノード ----
        # 全ゲストを直接ブリッジに繋ぐと vmbr0 に十数本のリンクが集中して
        # 蜘蛛の巣になる。VLAN ノードを挟むとブリッジ側は VLAN 数本で済む。
        for v in sorted({x for x in vid_of.values() if x},
                        key=lambda x: int(x) if x.isdigit() else 99):
            nodes.append(_node(f"vlan-{v}", [f"<b>VLAN {v}</b>"], TYPE["switch"], VM_BOX, location="gfo"))

        # ---- ゲスト ----
        for g in guests:
            name, is_router = g["label"], g["label"] == "vyos-router"
            lines = [f"<b>{name}</b>"]
            ips = ", ".join(g.get("ips") or [])
            if ips:
                lines.append(ips)
            if is_router:
                lines.append("eth1=LAN-TRUNK / eth2=WAN / eth0=vmbr0")
            # ⚠ 親は必ず「最小インターフェース名」で決める。エッジの出現順に頼ると
            #   複数NICのゲスト(tailscale)で実行ごとに VLAN が入れ替わり、
            #   リンクIDが変わって集計が unknown になる（実際に踏んだ）。
            eds = sorted(guest_edges.get(g["id"], []))
            if not is_router and eds:
                guest_parent[g["id"]] = eds[0][1]
            nodes.append(_node(name, lines,
                               TYPE["router"] if is_router else TYPE["guest"],
                               EDGE_BOX if is_router else VM_BOX,
                               location="会場" if is_router else "gfo"))

        # ---- リンク ----
        def _slug(x):
            return re.sub(r"[^A-Za-z0-9]+", "-", str(x)).strip("-").lower() or "x"

        def add(a, ap, b, bp, label=None, ltype=None, owner=None):
            # ⚠ リンクIDは連番ではなく内容から決定的に作る。
            #   /api/topology/unified と /api/metrics/links は別々に
            #   グラフを組み直すので、連番だと生成順のブレで対応が壊れる。
            lid = f"link-{_slug(a)}-{_slug(ap)}--{_slug(b)}-{_slug(bp)}"
            lk = {"id": lid, "arrow": "none",
                  "from": {"node": a, "port": ap or ""},
                  "to": {"node": b, "port": bp or ""}}
            if label:
                lk["label"] = label
            if ltype:
                lk["type"] = ltype
            links.append(lk)
            if owner:
                link_owner[lid] = owner

        # NetBox のケーブル。gfo 側の端（= X710）はルータに読み替える。
        # X710 は VM にパススルーされていて実体はルータのIFなので、これが正しい。
        # 上流SW(crs305-01)側の端は Internet ノードに畳む。
        iface_to_pci = {(d, i): s for s, (d, i, _, _) in PCI_JOIN.items()}
        vyos = next((g["label"] for g in guests if g["label"] == "vyos-router"), "vyos-router")
        for c in cables:
            ends = self._cable_ends(c)
            if not ends:
                continue
            (an, ai), (bn, bi) = ends
            on_wan = an in wan_devices or bn in wan_devices
            note = []
            for side in ((an, ai), (bn, bi)):
                slot = iface_to_pci.get(side)
                if slot:
                    j = PCI_JOIN[slot]
                    note.append(f"X710 {slot} ⇢ {j[2]}")
            # 端点の読み替え
            if (an, ai) in iface_to_pci:
                an, ai = vyos, PCI_JOIN[iface_to_pci[(an, ai)]][2]
            if (bn, bi) in iface_to_pci:
                bn, bi = vyos, PCI_JOIN[iface_to_pci[(bn, bi)]][2]
            if an in wan_devices:
                an, ai = "internet", f"uplink-{ai}"
            if bn in wan_devices:
                bn, bi = "internet", f"uplink-{bi}"
            label = "★ WAN 回線" if on_wan else "物理ケーブル"
            if note:
                label += "（PCIパススルー: " + " / ".join(note) + "）"
            add(an, ai, bn, bi, label, "dashed" if note else None)

        for hv in hostvlans:
            br = pnodes.get(hv_bridge.get(hv["id"]), {}).get("label")
            if br:
                add(f"host-{hv['label']}", hv["label"], br,
                    f"svi-{hv['label']}", hv.get("cidr", ""))
        if any(b["label"] == "vmbr0" for b in bridges):
            vy = next((g for g in guests if g["label"] == "vyos-router"), None)
            add("vyos-router", "eth0", "vmbr0", "trunk", "trunk 1;4;8", "trunk",
                owner={"vmid": vy.get("vmid"), "vtype": "qemu",
                       "name": "vyos-router"} if vy else None)

        vlan_members = {}   # vid -> [{vmid,vtype}] 集計用

        for g in guests:
            if g["label"] == "vyos-router":
                continue
            vtype = "qemu" if g.get("type") == "vm" else "lxc"
            # NIC ごとに1本ずつ引く。tailscale のように VLAN1/VLAN8 の両方に
            # 足を出しているゲストを1本に潰さない（事実と違う図になるため）。
            for dev, target in sorted(guest_edges.get(g["id"], [])):
                v = vid_of.get(target)
                owner = {"vmid": g.get("vmid"), "vtype": vtype,
                         "name": g["label"], "dev": dev}
                port = f"veth-{g['label']}-{dev}" if dev else f"veth-{g['label']}"
                if v:
                    add(g["label"], dev or "eth0", f"vlan-{v}", port,
                        f"VLAN {v}", owner=owner)
                    vlan_members.setdefault(v, []).append(owner)
                else:
                    br = pnodes.get(vlan_parent.get(target, target), {}).get("label")
                    if br:
                        add(g["label"], dev or "eth0", br, port, "untagged", owner=owner)

        # VLAN ノード → ブリッジ。単一の所有者がいないので配下ゲストの合計にする。
        vlan_seen = set()
        for vn in vlan_nodes:
            v = str(vn.get("vlan_id", ""))
            br = pnodes.get(vlan_parent.get(vn["id"], ""), {}).get("label")
            if not v or not br or v in vlan_seen:
                continue
            vlan_seen.add(v)
            add(f"vlan-{v}", "uplink", br, f"vlan{v}", f"VLAN {v}",
                owner={"kind": "aggregate", "members": vlan_members.get(v, [])})

        # 孤立ノードを落とす。NIC を出さなくしたことで、NIC 経由でしか繋がらない
        # ブリッジ(vmbrdhcp)がぶら下がりなしで残るため。
        linked = set()
        for lk in links:
            linked.add(lk["from"]["node"])
            linked.add(lk["to"]["node"])
        dropped = [n["id"] for n in nodes if n["id"] not in linked]
        if dropped:
            logger.info(f"Unified graph: dropped isolated nodes {dropped}")
        nodes = [n for n in nodes if n["id"] in linked]

        self.link_owner = link_owner
        return {
            "version": "1.0.0",
            "name": "GFO 統合トポロジ（会場物理 + Proxmox内部）",
            "description": "NetBox(DCIM) と Proxmox API を統合。継ぎ目は X710 の PCI パススルー。",
            "settings": {"direction": "TB", "theme": "dark"},
            "subgraphs": subgraphs,
            "nodes": nodes,
            "links": links,
        }

    @staticmethod
    def _cable_ends(cable):
        try:
            a = cable["a_terminations"][0]["object"]
            b = cable["b_terminations"][0]["object"]
            return (a["device"]["name"], a["name"]), (b["device"]["name"], b["name"])
        except (IndexError, KeyError, TypeError):
            return None
