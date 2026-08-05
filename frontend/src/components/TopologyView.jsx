import React, { useEffect, useRef, useState } from 'react';
import cytoscape from 'cytoscape';

// 階層レイアウト。上から 物理ノード → 物理NIC → ブリッジ → 直付けゲスト(+PCI) → VLAN → VLAN配下ゲスト
// 各ブリッジが必要とする横幅を先に見積もってから左右に並べるので、要素が重ならない。
const computeLayout = (nodes, edges) => {
  const SLOT_W = 145;        // ゲスト1つ分の横幅
  const PER_ROW = 5;         // 1行に並べるゲスト数の上限
  const ROW_H = 120;         // ゲストの行間
  const BRIDGE_GAP = 120;    // ブリッジ間の余白
  const Y_PHYS = -560;
  const Y_NIC = -400;
  const Y_BRIDGE = -250;
  const Y_DIRECT = -110;     // ブリッジ直付けゲスト（vyos など）
  const PCI_H = 64;          // PCIデバイスの縦積み間隔

  const byId = {};
  nodes.forEach((n) => { byId[n.id] = n; });

  const isBridge = (n) => n.type === 'bridge' || n.type === 'sdn_vnet';
  const isGuest = (n) => n.type === 'vm' || n.type === 'container';

  const bridges = nodes.filter(isBridge);
  const physNodes = nodes.filter((n) => n.type === 'physical_node');

  // --- 関係を辺から復元 ---
  const vlanParent = {};   // vlan   -> bridge
  const vlansOf = {};      // bridge -> [vlan]
  const nicsOf = {};       // bridge -> [nic/bond]
  const slavesOf = {};     // bond   -> [nic]
  const hostVlansOf = {};  // bridge -> [host_vlan]
  const pcisOf = {};       // vm     -> [pci]
  const guestsOf = {};     // bridge|vlan -> [guest]
  const assigned = new Set();   // ゲストは最初に見つかった親にだけ配置する

  const push = (map, k, v) => { (map[k] = map[k] || []).push(v); };

  edges.forEach((e) => {
    switch (e.type) {
      case 'vlan_connection':
        vlanParent[e.source] = e.target;
        push(vlansOf, e.target, e.source);
        break;
      case 'bridge_port':
        push(nicsOf, e.target, e.source);
        break;
      case 'bond_slave':
        push(slavesOf, e.target, e.source);
        break;
      case 'host_vlan_connection':
        push(hostVlansOf, e.target, e.source);
        break;
      case 'pci_passthrough':
        push(pcisOf, e.source, e.target);
        break;
      default:
        break;
    }
  });
  // ゲストは重複配置を避けるため別ループで（VLAN優先→ブリッジ直付け）
  edges.forEach((e) => {
    if (e.type !== 'network_connection') return;
    const g = byId[e.source];
    if (!g || !isGuest(g) || assigned.has(g.id)) return;
    if (byId[e.target]) { push(guestsOf, e.target, g.id); assigned.add(g.id); }
  });

  const slotsFor = (n) => Math.max(1, Math.min(n, PER_ROW));

  // --- 各ブリッジが必要とする横スロット数 ---
  const bridgeSlots = {};
  bridges.forEach((b) => {
    const vl = vlansOf[b.id] || [];
    const vlanSum = vl.reduce((acc, v) => acc + slotsFor((guestsOf[v] || []).length), 0);
    const direct = slotsFor((guestsOf[b.id] || []).length);
    bridgeSlots[b.id] = Math.max(vlanSum + Math.max(0, vl.length - 1) * 0.4, direct, 1.6);
  });

  const positions = {};
  const totalSlots = bridges.reduce((a, b) => a + bridgeSlots[b.id], 0);
  const totalW = totalSlots * SLOT_W + Math.max(0, bridges.length - 1) * BRIDGE_GAP;
  let cursor = -totalW / 2;

  bridges.forEach((b) => {
    const w = bridgeSlots[b.id] * SLOT_W;
    const cx = cursor + w / 2;
    cursor += w + BRIDGE_GAP;

    positions[b.id] = { x: cx, y: Y_BRIDGE };

    // 物理NIC / bond はブリッジの真上
    const nics = nicsOf[b.id] || [];
    const nicStart = cx - ((nics.length - 1) * 130) / 2;
    nics.forEach((nid, i) => {
      const nx = nicStart + i * 130;
      positions[nid] = { x: nx, y: Y_NIC };
      (slavesOf[nid] || []).forEach((sid, j) => {
        positions[sid] = { x: nx + (j - ((slavesOf[nid].length - 1) / 2)) * 110, y: Y_NIC - 95 };
      });
    });

    // ホストVLAN IF はブリッジの左脇（縦積み）
    (hostVlansOf[b.id] || []).forEach((hid, i) => {
      positions[hid] = { x: cx - w / 2 - 130, y: Y_BRIDGE + i * 64 };
    });

    // ブリッジ直付けゲスト（vyos など）＋その PCI を縦に
    const direct = guestsOf[b.id] || [];
    let deepest = Y_DIRECT;
    const dStart = cx - ((slotsFor(direct.length) - 1) * SLOT_W) / 2;
    direct.forEach((gid, i) => {
      const gx = dStart + (i % PER_ROW) * SLOT_W;
      const gy = Y_DIRECT + Math.floor(i / PER_ROW) * ROW_H;
      positions[gid] = { x: gx, y: gy };
      (pcisOf[gid] || []).forEach((pid, j) => {
        const py = gy + 90 + j * PCI_H;
        positions[pid] = { x: gx, y: py };
        deepest = Math.max(deepest, py);
      });
      deepest = Math.max(deepest, gy);
    });

    // VLAN 行は直付けゲスト・PCI の下に置く（重なり回避）
    const yVlan = deepest + 130;
    const vl = vlansOf[b.id] || [];
    if (vl.length) {
      const vlanWidths = vl.map((v) => slotsFor((guestsOf[v] || []).length) * SLOT_W);
      const vlanTotal = vlanWidths.reduce((a, x) => a + x, 0);
      let vc = cx - vlanTotal / 2;
      vl.forEach((vid, vi) => {
        const vw = vlanWidths[vi];
        const vx = vc + vw / 2;
        vc += vw;
        positions[vid] = { x: vx, y: yVlan };

        const gs = guestsOf[vid] || [];
        gs.forEach((gid, i) => {
          const row = Math.floor(i / PER_ROW);
          const inRow = Math.min(PER_ROW, gs.length - row * PER_ROW);
          const idx = i % PER_ROW;
          const gx = vx - ((inRow - 1) * SLOT_W) / 2 + idx * SLOT_W;
          const gy = yVlan + 130 + row * ROW_H;
          positions[gid] = { x: gx, y: gy };
          (pcisOf[gid] || []).forEach((pid, j) => {
            positions[pid] = { x: gx, y: gy + 88 + j * PCI_H };
          });
        });
      });
    }
  });

  // 物理ノードは最上段の中央
  if (physNodes.length > 0) {
    const spacing = 340;
    const start = -((physNodes.length - 1) * spacing) / 2;
    physNodes.forEach((pn, i) => {
      positions[pn.id] = { x: start + i * spacing, y: Y_PHYS };
    });
  }

  // 取りこぼしは最下段に横並び（重ならないよう十分下げる）
  const maxY = Object.values(positions).reduce((m, p) => Math.max(m, p.y), 0);
  let leftover = 0;
  nodes.forEach((n) => {
    if (!positions[n.id]) {
      positions[n.id] = { x: -400 + leftover * SLOT_W, y: maxY + 180 };
      leftover += 1;
    }
  });

  return positions;
};

const TopologyView = ({ topologyData }) => {
  const cyRef = useRef(null);
  const containerRef = useRef(null);
  const [selectedElement, setSelectedElement] = useState(null);

  useEffect(() => {
    if (!topologyData || !containerRef.current) return;

    const positions = computeLayout(topologyData.nodes, topologyData.edges);

    const cy = cytoscape({
      container: containerRef.current,

      elements: {
        nodes: topologyData.nodes.map(node => ({
          data: { id: node.id, label: node.label, type: node.type, ...node }
        })),
        edges: topologyData.edges.map((edge, idx) => ({
          data: {
            id: `${edge.source}-${edge.target}-${edge.interface || edge.type || idx}`,
            source: edge.source,
            target: edge.target,
            type: edge.type,
            ...edge
          }
        }))
      },

      style: [
        // Base node
        {
          selector: 'node',
          style: {
            'label': 'data(label)',
            'text-valign': 'bottom',
            'text-halign': 'center',
            'text-margin-y': 8,
            'font-size': '11px',
            'font-family': '-apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif',
            'width': '50px',
            'height': '50px',
            'border-width': '2px',
            'border-color': '#ddd',
            'background-color': '#fff',
            'text-max-width': '100px',
            'text-wrap': 'ellipsis',
            'color': '#374151'
          }
        },
        // Bridge
        {
          selector: 'node[type="bridge"]',
          style: {
            'shape': 'round-rectangle',
            'background-color': '#6366F1',
            'width': '100px',
            'height': '55px',
            'color': '#fff',
            'text-valign': 'center',
            'text-margin-y': 0,
            'font-size': '14px',
            'font-weight': 'bold',
            'text-outline-width': 2,
            'text-outline-color': '#6366F1',
            'border-width': 0
          }
        },
        // SDN VNet
        {
          selector: 'node[type="sdn_vnet"]',
          style: {
            'shape': 'round-rectangle',
            'background-color': '#EC4899',
            'width': '100px',
            'height': '55px',
            'color': '#fff',
            'text-valign': 'center',
            'text-margin-y': 0,
            'font-size': '14px',
            'font-weight': 'bold',
            'text-outline-width': 2,
            'text-outline-color': '#EC4899',
            'border-width': 0
          }
        },
        // VLAN
        {
          selector: 'node[type="vlan"]',
          style: {
            'shape': 'diamond',
            'background-color': '#06B6D4',
            'width': '70px',
            'height': '70px',
            'color': '#fff',
            'text-valign': 'center',
            'text-margin-y': 0,
            'font-size': '12px',
            'font-weight': 'bold',
            'text-outline-width': 2,
            'text-outline-color': '#06B6D4',
            'border-width': 0
          }
        },
        // Running VM
        {
          selector: 'node[type="vm"][status="running"]',
          style: {
            'shape': 'ellipse',
            'background-color': '#10B981',
            'border-color': '#059669',
            'border-width': '2px',
            'width': '55px',
            'height': '55px',
            'color': '#1F2937',
            'font-weight': '500'
          }
        },
        // Stopped VM
        {
          selector: 'node[type="vm"][status="stopped"]',
          style: {
            'shape': 'ellipse',
            'background-color': '#E5E7EB',
            'border-color': '#D1D5DB',
            'border-width': '1px',
            'width': '40px',
            'height': '40px',
            'color': '#9CA3AF',
            'font-size': '9px',
            'opacity': 0.6
          }
        },
        // Container
        {
          selector: 'node[type="container"]',
          style: {
            'shape': 'hexagon',
            'background-color': '#F59E0B',
            'border-color': '#D97706',
            'border-width': '2px',
            'width': '55px',
            'height': '55px'
          }
        },
        // Physical node
        {
          selector: 'node[type="physical_node"]',
          style: {
            'shape': 'round-rectangle',
            'background-color': '#3B82F6',
            'width': '120px',
            'height': '50px',
            'font-weight': 'bold',
            'color': '#fff',
            'text-valign': 'center',
            'text-margin-y': 0,
            'text-outline-width': 2,
            'text-outline-color': '#3B82F6',
            'border-width': 0
          }
        },
        // Physical NIC (ホストの物理インターフェース)
        {
          selector: 'node[type="physical_nic"]',
          style: {
            'shape': 'rectangle',
            'background-color': '#0F766E',
            'border-color': '#134E4A',
            'border-width': '2px',
            'width': '72px',
            'height': '30px',
            'color': '#fff',
            'text-valign': 'center',
            'text-margin-y': 0,
            'font-size': '10px',
            'font-weight': 'bold',
            'text-outline-width': 2,
            'text-outline-color': '#0F766E'
          }
        },
        // Bond
        {
          selector: 'node[type="bond"]',
          style: {
            'shape': 'barrel',
            'background-color': '#0D9488',
            'border-width': 0,
            'width': '82px',
            'height': '34px',
            'color': '#fff',
            'text-valign': 'center',
            'text-margin-y': 0,
            'font-size': '10px',
            'font-weight': 'bold',
            'text-outline-width': 2,
            'text-outline-color': '#0D9488'
          }
        },
        // Host VLAN interface (ホスト自身の管理IPが載るVLAN IF)
        {
          selector: 'node[type="host_vlan"]',
          style: {
            'shape': 'tag',
            'background-color': '#0891B2',
            'border-width': 0,
            'width': '78px',
            'height': '32px',
            'color': '#fff',
            'text-valign': 'center',
            'text-margin-y': 0,
            'font-size': '10px',
            'font-weight': 'bold',
            'text-outline-width': 2,
            'text-outline-color': '#0891B2'
          }
        },
        // PCI passthrough device
        {
          selector: 'node[type="pci_device"]',
          style: {
            'shape': 'cut-rectangle',
            'background-color': '#BE185D',
            'border-color': '#9D174D',
            'border-width': '2px',
            'width': '100px',
            'height': '44px',
            'color': '#fff',
            'font-size': '9px',
            'font-weight': 'bold',
            'text-valign': 'center',
            'text-margin-y': 0,
            'text-wrap': 'wrap',
            'text-max-width': '92px',
            'text-outline-width': 2,
            'text-outline-color': '#BE185D'
          }
        },
        // Edge base
        {
          selector: 'edge',
          style: {
            'width': 1.5,
            'line-color': '#CBD5E1',
            'curve-style': 'bezier',
            'target-arrow-shape': 'none',
            'opacity': 0.6
          }
        },
        // 物理ポート → ブリッジ
        {
          selector: 'edge[type="bridge_port"]',
          style: {
            'line-color': '#0F766E',
            'width': 3.5,
            'opacity': 0.85
          }
        },
        // bond スレーブ
        {
          selector: 'edge[type="bond_slave"]',
          style: {
            'line-color': '#0D9488',
            'width': 2.5,
            'line-style': 'dashed'
          }
        },
        // ホストVLAN → ブリッジ
        {
          selector: 'edge[type="host_vlan_connection"]',
          style: {
            'line-color': '#0891B2',
            'width': 2,
            'line-style': 'dotted',
            'opacity': 0.8
          }
        },
        // PCI パススルー
        {
          selector: 'edge[type="pci_passthrough"]',
          style: {
            'line-color': '#BE185D',
            'width': 3,
            'line-style': 'dashed',
            'target-arrow-shape': 'triangle',
            'target-arrow-color': '#BE185D',
            'opacity': 0.9
          }
        },
        // Network connection
        {
          selector: 'edge[type="network_connection"]',
          style: {
            'line-color': '#94A3B8',
            'width': 1.5
          }
        },
        // VLAN connection
        {
          selector: 'edge[type="vlan_connection"]',
          style: {
            'line-color': '#06B6D4',
            'width': 2.5,
            'line-style': 'dashed'
          }
        },
        // Physical connection
        {
          selector: 'edge[type="physical_connection"]',
          style: {
            'line-color': '#3B82F6',
            'width': 3
          }
        },
        // Hosts edge
        {
          selector: 'edge[type="hosts"]',
          style: {
            'line-color': '#E2E8F0',
            'width': 1,
            'line-style': 'dotted',
            'opacity': 0.4
          }
        },
        // Selected
        {
          selector: ':selected',
          style: {
            'border-width': '3px',
            'border-color': '#F59E0B',
            'overlay-color': '#F59E0B',
            'overlay-padding': 6,
            'overlay-opacity': 0.1
          }
        },
        // Highlight classes
        {
          selector: '.highlighted',
          style: {
            'opacity': 1,
            'border-width': '3px',
            'border-color': '#F59E0B'
          }
        },
        {
          selector: '.dimmed',
          style: { 'opacity': 0.12 }
        },
        {
          selector: 'edge.highlighted',
          style: {
            'opacity': 1,
            'width': 3,
            'line-color': '#F59E0B'
          }
        }
      ],

      layout: {
        name: 'preset',
        positions: (node) => positions[node.id()] || { x: 0, y: 0 },
        fit: true,
        padding: 80
      },

      minZoom: 0.3,
      maxZoom: 3
    });

    // Click: highlight neighbors
    cy.on('tap', 'node', (event) => {
      const node = event.target;
      setSelectedElement(node.data());
      cy.elements().addClass('dimmed');
      node.removeClass('dimmed').addClass('highlighted');
      node.connectedEdges().removeClass('dimmed').addClass('highlighted');
      node.neighborhood().nodes().removeClass('dimmed').addClass('highlighted');
    });

    cy.on('tap', 'edge', (event) => {
      const edge = event.target;
      setSelectedElement(edge.data());
      cy.elements().addClass('dimmed');
      edge.removeClass('dimmed').addClass('highlighted');
      edge.source().removeClass('dimmed').addClass('highlighted');
      edge.target().removeClass('dimmed').addClass('highlighted');
    });

    cy.on('tap', (event) => {
      if (event.target === cy) {
        setSelectedElement(null);
        cy.elements().removeClass('dimmed highlighted');
      }
    });

    cyRef.current = cy;
    return () => { if (cyRef.current) cyRef.current.destroy(); };
  }, [topologyData]);

  return (
    <div style={{ position: 'relative', height: '100%', width: '100%' }}>
      <div
        ref={containerRef}
        style={{ width: '100%', height: '100%', backgroundColor: '#F8FAFC' }}
      />

      {/* Inline legend */}
      <div style={{
        position: 'absolute', bottom: 16, left: 16,
        background: 'rgba(255,255,255,0.92)', borderRadius: 10,
        padding: '10px 16px', fontSize: 12, boxShadow: '0 2px 12px rgba(0,0,0,0.08)',
        display: 'flex', gap: 16, alignItems: 'center', flexWrap: 'wrap'
      }}>
        <LegendDot color="#10B981" label="Running VM" />
        <LegendDot color="#E5E7EB" label="Stopped VM" />
        <LegendHex color="#F59E0B" label="LXC" />
        <LegendRect color="#6366F1" label="Bridge" />
        <LegendRect color="#EC4899" label="SDN VNet" />
        <LegendDiamond color="#06B6D4" label="VLAN" />
        <LegendRect color="#3B82F6" label="Physical Node" />
        <LegendRect color="#0F766E" label="物理NIC" />
        <LegendRect color="#0891B2" label="ホストVLAN IF" />
        <LegendRect color="#BE185D" label="PCIパススルー" />
      </div>

      {/* Detail panel */}
      {selectedElement && (
        <div style={{
          position: 'absolute', top: 16, right: 16, width: 300,
          maxHeight: 'calc(100% - 32px)',
          padding: '20px', backgroundColor: 'rgba(255,255,255,0.95)',
          borderRadius: 12, boxShadow: '0 4px 24px rgba(0,0,0,0.12)',
          overflowY: 'auto', backdropFilter: 'blur(8px)'
        }}>
          <button
            onClick={() => {
              setSelectedElement(null);
              cyRef.current?.elements().removeClass('dimmed highlighted');
            }}
            style={{
              position: 'absolute', top: 8, right: 12, border: 'none',
              background: 'none', fontSize: 18, cursor: 'pointer', color: '#9CA3AF'
            }}
          >
            &times;
          </button>

          <h3 style={{ margin: '0 0 12px', fontSize: 16, color: '#1F2937' }}>
            {selectedElement.label || selectedElement.id}
          </h3>

          <div style={{ fontSize: 14, lineHeight: 1.8 }}>
            <DetailRow label="Type" value={selectedElement.type} />
            {selectedElement.status && (
              <DetailRow label="Status" value={
                <span style={{
                  color: selectedElement.status === 'running' ? '#10B981' : '#EF4444',
                  fontWeight: 600
                }}>
                  {selectedElement.status}
                </span>
              } />
            )}
            {selectedElement.vmid != null && <DetailRow label="VMID" value={selectedElement.vmid} />}
            {selectedElement.node && <DetailRow label="Host" value={selectedElement.node} />}
            {selectedElement.cpu > 0 && <DetailRow label="CPU" value={`${selectedElement.cpu} cores`} />}
            {selectedElement.mem > 0 && <DetailRow label="Memory" value={`${(selectedElement.mem / 1024 / 1024 / 1024).toFixed(1)} GB`} />}
            {selectedElement.ips && selectedElement.ips.length > 0 && (
              <DetailRow label="IP" value={selectedElement.ips.join(', ')} />
            )}
            {selectedElement.interface && <DetailRow label="Interface" value={selectedElement.interface} />}
            {selectedElement.mac && <DetailRow label="MAC" value={selectedElement.mac} />}
            {selectedElement.vlan && <DetailRow label="VLAN" value={selectedElement.vlan} />}
            {selectedElement.vlan_id && <DetailRow label="VLAN ID" value={selectedElement.vlan_id} />}
            {selectedElement.parent_bridge && <DetailRow label="Parent Bridge" value={selectedElement.parent_bridge} />}
            {selectedElement.zone && <DetailRow label="Zone" value={selectedElement.zone} />}
            {selectedElement.zone_type && <DetailRow label="Zone Type" value={selectedElement.zone_type} />}
            {selectedElement.cidr && <DetailRow label="CIDR" value={selectedElement.cidr} />}
            {selectedElement.gateway && <DetailRow label="Gateway" value={selectedElement.gateway} />}
            {selectedElement.snat != null && <DetailRow label="SNAT" value={selectedElement.snat ? 'Enabled' : 'Disabled'} />}
            {/* ブリッジ配下の物理ポート */}
            {selectedElement.bridge_ports && <DetailRow label="Bridge Ports" value={selectedElement.bridge_ports} />}
            {selectedElement.vlan_aware != null && selectedElement.type === 'bridge' && (
              <DetailRow label="VLAN Aware" value={selectedElement.vlan_aware ? 'Yes' : 'No'} />
            )}
            {/* 物理NIC / bond / ホストVLAN */}
            {selectedElement.type === 'physical_nic' && (
              <DetailRow label="Link" value={selectedElement.active ? 'Up' : 'Down'} />
            )}
            {selectedElement.slaves && <DetailRow label="Bond Slaves" value={selectedElement.slaves} />}
            {selectedElement.bond_mode && <DetailRow label="Bond Mode" value={selectedElement.bond_mode} />}
            {selectedElement.raw_device && <DetailRow label="Raw Device" value={selectedElement.raw_device} />}
            {selectedElement.address && <DetailRow label="Address" value={selectedElement.address} />}
            {/* PCIパススルー */}
            {selectedElement.slot && <DetailRow label="PCI Slot" value={selectedElement.slot} />}
            {selectedElement.vendor && <DetailRow label="Vendor" value={selectedElement.vendor} />}
            {selectedElement.device_name && <DetailRow label="Device" value={selectedElement.device_name} />}
            {selectedElement.iommugroup !== '' && selectedElement.iommugroup != null && (
              <DetailRow label="IOMMU Group" value={selectedElement.iommugroup} />
            )}
          </div>
        </div>
      )}
    </div>
  );
};

const DetailRow = ({ label, value }) => (
  <div style={{ display: 'flex', justifyContent: 'space-between' }}>
    <span style={{ color: '#6B7280', fontWeight: 500 }}>{label}</span>
    <span style={{ color: '#1F2937' }}>{value}</span>
  </div>
);

const LegendDot = ({ color, label }) => (
  <span style={{ display: 'flex', alignItems: 'center', gap: 4 }}>
    <span style={{ display: 'inline-block', width: 10, height: 10, borderRadius: '50%', background: color }} />
    {label}
  </span>
);

const LegendRect = ({ color, label }) => (
  <span style={{ display: 'flex', alignItems: 'center', gap: 4 }}>
    <span style={{ display: 'inline-block', width: 14, height: 10, borderRadius: 3, background: color }} />
    {label}
  </span>
);

const LegendHex = ({ color, label }) => (
  <span style={{ display: 'flex', alignItems: 'center', gap: 4 }}>
    <svg width="12" height="12" viewBox="0 0 12 12">
      <polygon points="6,0 11,3 11,9 6,12 1,9 1,3" fill={color} />
    </svg>
    {label}
  </span>
);

const LegendDiamond = ({ color, label }) => (
  <span style={{ display: 'flex', alignItems: 'center', gap: 4 }}>
    <span style={{
      display: 'inline-block', width: 10, height: 10,
      background: color, transform: 'rotate(45deg)'
    }} />
    {label}
  </span>
);

export default TopologyView;
