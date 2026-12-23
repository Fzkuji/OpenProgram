# `openprogram/operations/mesh/`

> Symmetric N-computer mesh federation coordinator, routing & CRDT sync.

## Files in this directory

- **`approval_bridge.py`** — Cross-computer approval, four-eyes quorum & question wait federation across paired nodes
- **`capability_proxy.py`** — Zero-Secret P2P Capability Credential Proxy & Ephemeral Loopback Egress Broker
- **`continuity.py`** — Live Multi-Device Session Presence, Turn-Steering Lease & DLP-Scrubbed Universal Clipboard
- **`coordinator.py`** — Symmetric N-computer mesh coordinator: mutual pairing, transitive auto-mesh, any-node routing & CRDT sync
- **`ending.py`** — Ending the tasks a mesh connection started
- **`lan_discovery.py`** — Zero-config local-network (mDNS/UDP) peer auto-discovery and automatic DHCP route healing
- **`llm_mesh_bridge.py`** — Zero-cost peer GPU local-LLM inference pool discovery & TenantProviderPoolStore bridge
- **`p2p_nat.py`** — Serverless P2P NAT traversal helpers: Global IPv6 discovery, dual CN/Global RFC 5389 STUN & NAT-PMP/UPnP
- **`p2p_pairing.py`** — Zero-server serverless ``op2p://v1/`` peer pairing bootstrap using X25519 + NAT endpoint bundles
- **`p2p_quic.py`** — Zero-server QUIC / HTTP/3 & MASQUE CONNECT-UDP P2P transport for OpenProgram Mesh
- **`p2p_rendezvous.py`** — Zero-server encrypted blind-mailbox P2P rendezvous & BYO TURN discovery
- **`p2p_tcp.py`** — Serverless P2P E2EE direct TCP/TLS-grade transport with simultaneous-open and UPnP mapping
- **`p2p_turn.py`** — RFC 5766 / 8656 async TURN/TURNS relay client for symmetric NAT traversal
- **`p2p_udp.py`** — Serverless P2P E2EE UDP hole-punching, reliable MTU-safe framing & 1-hop Peer-Hop bounce transport
- **`port_tunnel.py`** — Signed Cross-Node Loopback Port Tunneling (127.0.0.1 proxying w/ SHA-256 token & CSP sandbox)
- **`pty_bridge.py`** — Cross-Node Streaming Multiplayer PTY Manager (POSIX PTY, Windows pseudo console, DLP scrubbing, instant revocation)
- **`relay_client.py`** — Outbound WebSocket client connecting NAT-isolated nodes to remote blind E2EE relay servers
- **`relay_rpc.py`** — Wire-live E2EE RPC multiplex channel over MeshRelayBroker with zero-trust peer ACLs
- **`relay_tunnel.py`** — Zero-Config E2EE NAT Relay & Blind Frame Broker (X25519 + HKDF-SHA256 + AES-256-GCM)
- **`remote_ops.py`** — Project-confined multi-computer filesystem ops, audited remote exec & atomic session handoff
- **`scheduler.py`** — Constraint-aware heterogeneous multi-computer compute scheduler & GPU/RAM lease bin-packer
- **`session_sync.py`** — Bidirectional secret-scrubbed SessionStore DAG replication across paired mesh computers
- **`telemetry.py`** — Hardware, runtime toolchain, GPU, battery & local LLM prober for multi-computer mesh scheduling
- **`transport.py`** — The connections of the mesh in the Worker, held only while the mesh has to run
- **`transport_loop.py`** — Run a P2P transport's coroutines on the event loop that owns its sockets
- **`turn_stream.py`** — Live token-by-token cross-computer turn streaming and mirror fanout for unified multi-computer UX
- **`unified_exec.py`** — Unified mesh:// URI resolver and cross-computer command/file orchestrator
- **`use.py`** — Whether the mesh has to run here now, and until when
- **`visual_proxy.py`** — Cross-mesh remote visual runtime proxy & peer-hosted visual driver lifecycle
- **`workspace_sync.py`** — Continuous Content-Addressed Merkle Delta Sync for paired project workspaces
- **`workspace_watcher.py`** — Local filesystem watcher for P2P bidirectional workspace sync

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
