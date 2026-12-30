#### Credit goes to Realms of Exether Team/AI and miki4920
#### This file is apparently mostly AI-generated. It is what is is


# Generate common/travel_network/naval_network.txt for a V3 mod from provinces.png, default.map and state_regions.
# Usage: python build_naval_network.py <mod_root> [network_file] [report_dir]
import csv, math, re, struct, sys
from collections import defaultdict
from pathlib import Path
import numpy as np
from PIL import Image
from scipy import ndimage
from scipy.spatial import Delaunay, cKDTree

APPROACH = 6        # how far out to sea a harbor's first lane node sits
MIN_GAP, MAX_GAP = 16, 90
MAX_SEG = 24        # longest edge before it gets subdivided
WRAP_BAND = 150
HUB_LINKS, HUB_LINK_MAX = 2, 150

update = '--update' in sys.argv
if update: sys.argv.remove('--update')
if len(sys.argv) not in (2, 3, 4):
    raise SystemExit('Usage: python build_naval_network.py <mod_root> [network_file] [report_dir] [--update]')
mod = Path(sys.argv[1])
network_path = Path(sys.argv[2]) if len(sys.argv) > 2 else mod / 'common' / 'travel_network' / 'naval_network.txt'
out = Path(sys.argv[3]) if len(sys.argv) > 3 else mod / 'tools' / 'naval_network_build'
network_path.parent.mkdir(parents=True, exist_ok=True)
hexes = lambda s: {int(h[1:], 16) for h in re.findall(r'x[0-9A-Fa-f]{6}', s)}

dm = (mod / 'map_data/default.map').read_text(encoding='utf-8-sig')
seas = hexes(re.search(r'sea_starts\s*=\s*\{([^}]*)\}', dm)[1])
lakes = hexes(re.search(r'lakes\s*=\s*\{([^}]*)\}', dm)[1])

state_of, impassable, port_of, sea_region_prov = {}, set(), {}, {}
for f in sorted((mod / 'map_data/state_regions').glob('*.txt')):
    for name, body in re.findall(r'(STATE_\w+)\s*=\s*\{(.*?)\n\}', re.sub(r'#[^\n]*', '', f.read_text(encoding='utf-8-sig')), re.S):
        provs = hexes(re.search(r'provinces\s*=\s*\{([^}]*)\}', body)[1])
        for p in provs: state_of[p] = name
        m = re.search(r'\bid\s*=\s*(\d+)', body)
        if m and provs and provs <= seas: sea_region_prov[int(m[1])] = min(provs)
        m = re.search(r'impassable\s*=\s*\{([^}]*)\}', body)
        if m: impassable |= hexes(m[1])
        m = re.search(r'port\s*=\s*(x[0-9A-Fa-f]{6})', body)
        if m: port_of[name] = int(m[1][1:], 16)

a = np.asarray(Image.open(mod / 'map_data/provinces.png').convert('RGB')).astype(np.uint32)
ids = (a[..., 0] << 16) | (a[..., 1] << 8) | a[..., 2]
H, W = ids.shape
nav_ids = np.array(sorted(seas - impassable), dtype=np.uint32)
nav = np.isin(ids, nav_ids)
land = ~np.isin(ids, np.array(sorted(seas | lakes), dtype=np.uint32))
print(f'map {W}x{H}, navigable seas {len(nav_ids)}, impassable seas {len(seas & impassable)}')

# distance to the nearest non-navigable pixel, with x wrap handled by padding
pad = np.concatenate([nav[:, -WRAP_BAND:], nav, nav[:, :WRAP_BAND]], axis=1)
dist = ndimage.distance_transform_edt(pad)[:, WRAP_BAND:-WRAP_BAND]

def clear(p, q):
    """True if the straight segment p->q (q may be unwrapped past the seam) stays on navigable sea."""
    n = max(2, int(math.dist(p, q)) + 1)
    xs = np.rint(np.linspace(p[0], q[0], n)).astype(int) % W
    ys = np.clip(np.rint(np.linspace(p[1], q[1], n)).astype(int), 0, H - 1)
    return bool(nav[ys, xs].all())

SPLNET_VALUE_SIZE = {0x000c: 4, 0x0014: 4, 0x000d: 4, 0x000e: 1, 0x0167: 8, 0x029c: 8, 0x0317: 8}
NAVAL_ANCHOR, CONTROL_POINT = 0x800000, 0x10000000

def read_spline_anchors(path):
    data, i, stack, key, rec, anchors = path.read_bytes(), 0, [], None, None, {}
    while i < len(data):
        t = struct.unpack_from('<H', data, i)[0]; i += 2
        if t == 0x0001: continue
        if t == 0x0003:
            stack.append(key); key = None
            if stack[:1] == [0x05f4] and len(stack) == 2: rec = [None, []]
        elif t == 0x0004:
            if stack[:1] == [0x05f4] and len(stack) == 2: anchors[rec[0]] = tuple(rec[1])
            stack.pop(); key = None
            if not stack and anchors: break
        elif t in (0x000f, 0x0017):
            i += 2 + struct.unpack_from('<H', data, i)[0]; key = None
        elif t not in SPLNET_VALUE_SIZE: key = t
        else:
            v = data[i:i + SPLNET_VALUE_SIZE[t]]; i += SPLNET_VALUE_SIZE[t]
            if stack[:1] == [0x05f4] and len(stack) == 2 and key == 0x000b: rec[0] = struct.unpack('<I', v)[0]
            elif stack[:1] == [0x05f4] and len(stack) == 3 and stack[2] == 0x004c: rec[1].append(struct.unpack('<f', v)[0])
            key = None
    return anchors

def nearest_clear(x, y, pts, tree, n):
    best = {}
    for shift in (0, W, -W):
        ds, js = tree.query((x + shift, y), k=min(12, len(pts)))
        for d, j in zip(np.atleast_1d(ds), np.atleast_1d(js)):
            j = int(j)
            if d <= HUB_LINK_MAX and d < best.get(j, 1e9) and clear((x, y), (pts[j][0] - shift, pts[j][1])): best[j] = d
    return sorted(best, key=best.get)[:n]

def sea_hub_bridges(sea_points):
    pts = np.array(sea_points, float); tree = cKDTree(pts)
    hubs, skipped_hubs = [], []
    for aid, (ax, az) in sorted(read_spline_anchors(mod / 'gfx/map/spline_network/spline_network.splnet').items()):
        if not NAVAL_ANCHOR <= aid < CONTROL_POINT or (aid - NAVAL_ANCHOR) // 100 not in sea_region_prov: continue
        x, y = int(ax) % W, min(H - 1, max(0, int(H - az)))
        if not nav[y, x]: skipped_hubs.append(f'{aid} (not on navigable sea)'); continue
        links = nearest_clear(x, y, pts, tree, HUB_LINKS)
        if not links: skipped_hubs.append(f'{aid} (no clear water to the grid)'); continue
        hubs.append((int(ids[y, x]), x, y, links))
    return hubs, skipped_hubs

def read_network(path):
    text = path.read_text(encoding='utf-8-sig')
    return ([(int(p, 16), int(x), H - 1 - int(y), typ) for p, x, y, typ in re.findall(r'province=x([0-9A-Fa-f]{6}) x=(\d+) y=(\d+) type=(\w+)', text)],
            [(int(a_), int(b_)) for a_, b_ in re.findall(r'from=(\d+) to=(\d+)', text)])

def write_network(path, nodes, conns):
    with open(path, 'w', encoding='utf-8-sig', newline='\n') as f:
        # Image arrays use top-left origin; Victoria 3 travel-network Y uses bottom-left origin.
        f.write('nodes={ ' + ' '.join('{\nprovince=x%06X x=%d y=%d type=%s\t}' % (p, x, H - 1 - y, typ) for p, x, y, typ in nodes) + ' }\n')
        f.write('connections={ ' + ' '.join('{\nfrom=%d to=%d \t}' % c for c in conns) + ' }\n')

# --- harbors: one per coastal land province, linked to an approach point just offshore
nb = np.zeros_like(nav)
nb[1:, :] |= nav[:-1, :]; nb[:-1, :] |= nav[1:, :]
nb |= np.roll(nav, 1, 1) | np.roll(nav, -1, 1)
coast = land & nb
cy, cx = np.nonzero(coast)
by_prov = defaultdict(list)
for y, x, p in zip(cy, cx, ids[cy, cx]): by_prov[int(p)].append((x, y))

harbors, skipped = [], defaultdict(list)
for p, pts in sorted(by_prov.items()):
    if p in impassable: skipped['impassable'].append(p); continue
    if p not in state_of: skipped['not in any state'].append(p); continue
    xs = np.array([q[0] for q in pts], float); ys = np.array([q[1] for q in pts], float)
    ang = xs / W * 2 * math.pi   # circular mean so provinces on the seam don't average to mid-map
    mx = (math.atan2(np.sin(ang).mean(), np.cos(ang).mean()) % (2 * math.pi)) / (2 * math.pi) * W
    dx = np.minimum(abs(xs - mx), W - abs(xs - mx))
    k = int(np.argmin(dx ** 2 + (ys - ys.mean()) ** 2))
    hx, hy = pts[k]
    best = None
    for r in range(1, 25):
        y0, y1 = max(0, hy - r), min(H, hy + r + 1)
        xr = np.arange(hx - r, hx + r + 1) % W
        win = dist[y0:y1][:, xr]
        cand = np.argwhere(win >= min(APPROACH, max(1, dist[y0:y1][:, xr].max())))
        cand = [(int(xr[c[1]]), int(y0 + c[0])) for c in cand]
        cand.sort(key=lambda q: min(abs(q[0] - hx), W - abs(q[0] - hx)) ** 2 + (q[1] - hy) ** 2)
        if cand and r >= APPROACH: best = cand[0]; break
    if best is None: skipped['no reachable sea'].append(p); continue
    # Harbor nodes carry the coastal land province ID, but their coordinates must sit offshore.
    water_neighbors = []
    for wx, wy in (((hx - 1) % W, hy), ((hx + 1) % W, hy), (hx, hy - 1), (hx, hy + 1)):
        if 0 <= wy < H and nav[wy, wx]: water_neighbors.append((wx, wy))
    if not water_neighbors: skipped['no adjacent navigable sea'].append(p); continue
    harbor_water = min(water_neighbors, key=lambda q: min(abs(q[0] - best[0]), W - abs(q[0] - best[0])) ** 2 + (q[1] - best[1]) ** 2)
    harbors.append((p, hx, hy, best, harbor_water))
print(f'harbors {len(harbors)}', {k: len(v) for k, v in skipped.items()})

# --- sea nodes: forced approach points + every sea province's deepest pixel, then variable-density fill
forced = [h[3] for h in harbors]
for s in nav_ids:
    m = ids == s
    if not m.any(): continue
    d = np.where(m, dist, -1)
    y, x = np.unravel_index(int(np.argmax(d)), d.shape); forced.append((int(x), int(y)))

gy, gx = np.mgrid[2:H:4, 2:W:4]
ok = nav[gy, gx] & (dist[gy, gx] >= 2)
cand = list(zip(gx[ok].tolist(), gy[ok].tolist()))
cand.sort(key=lambda q: -dist[q[1], q[0]])
CELL = MIN_GAP
grid = defaultdict(list)
pts = []
def far_enough(x, y, r):
    for ix in range(int((x - r) // CELL) - 1, int((x + r) // CELL) + 2):
        for iy in range(int((y - r) // CELL) - 1, int((y + r) // CELL) + 2):
            for (qx, qy) in grid[(ix % (W // CELL + 1), iy)]:
                ddx = min(abs(qx - x), W - abs(qx - x))
                if ddx * ddx + (qy - y) ** 2 < r * r: return False
    return True
def add(x, y):
    grid[(int(x // CELL) % (W // CELL + 1), int(y // CELL))].append((x, y)); pts.append((x, y)); return len(pts) - 1
approach_idx = {}
for q in dict.fromkeys(forced):
    approach_idx[q] = add(*q) if far_enough(q[0], q[1], 3) else None
for x, y in cand:
    r = min(MAX_GAP, max(MIN_GAP, 0.8 * dist[y, x]))
    if far_enough(x, y, r): add(x, y)
P = np.array(pts, float)
print(f'sea sample points {len(P)}')

# --- edges: Delaunay (with seam copies) -> keep sea-clear edges -> relative neighbourhood graph -> reconnect
left, right = np.nonzero(P[:, 0] < WRAP_BAND)[0], np.nonzero(P[:, 0] > W - WRAP_BAND)[0]
ext = np.vstack([P, P[left] + [W, 0], P[right] - [W, 0]])
orig = np.concatenate([np.arange(len(P)), left, right])
tri = Delaunay(ext)
cand_e = {}
for s in tri.simplices:
    for i, j in ((s[0], s[1]), (s[1], s[2]), (s[0], s[2])):
        a_, b_ = orig[i], orig[j]
        if a_ == b_: continue
        key = (min(a_, b_), max(a_, b_))
        if key in cand_e: continue
        L = math.dist(ext[i], ext[j])
        if L > 4 * MAX_GAP: continue
        cand_e[key] = (L, tuple(ext[i]), tuple(ext[j]))
valid = {k: v for k, v in cand_e.items() if clear(v[1], v[2])}
nbrs = defaultdict(dict)
for (i, j), (L, _, _) in valid.items(): nbrs[i][j] = L; nbrs[j][i] = L
keep = set()
for (i, j), (L, _, _) in valid.items():
    if not any(max(nbrs[i][k], nbrs[j].get(k, 1e9)) < L for k in nbrs[i] if k != j): keep.add((i, j))
parent = list(range(len(P)))
def find(u):
    while parent[u] != u: parent[u] = parent[parent[u]]; u = parent[u]
    return u
for i, j in keep: parent[find(i)] = find(j)
for (i, j), (L, _, _) in sorted(valid.items(), key=lambda kv: kv[1][0]):
    if find(i) != find(j): parent[find(i)] = find(j); keep.add((i, j))

# straits from adjacencies.csv: link the closest node pair of the two seas (csv coordinates are unreliable)
tree = cKDTree(P)
prov_of_pt = ids[P[:, 1].astype(int), P[:, 0].astype(int)]
straits = 0
for row in csv.DictReader(open(mod / 'map_data/adjacencies.csv', encoding='utf-8-sig'), delimiter=';'):
    if not row['Type'].startswith('canal'): continue
    fa, fb = (np.nonzero(prov_of_pt == int(row[k][1:], 16))[0] for k in ('From', 'To'))
    if not len(fa) or not len(fb):
        print('  strait not linked (sea has no nodes):', row['Comment'] or row['Type']); continue
    d, j = cKDTree(P[fb]).query(P[fa])
    i = int(np.argmin(d))
    e = (int(min(fa[i], fb[j[i]])), int(max(fa[i], fb[j[i]])))
    if e not in keep: keep.add(e); straits += 1
print(f'sea edges {len(keep)} (from {len(valid)} sea-clear Delaunay edges), straits linked {straits}')

# --- emit: subdivide long edges so every province a lane crosses gets a node
nodes, conns = [], []
sea_node = {}
def node(prov, x, y, typ):
    nodes.append((prov, int(x), int(y), typ)); return len(nodes) - 1
for i, (x, y) in enumerate(P):
    sea_node[i] = node(int(ids[int(y), int(x)]), x, y, 'sea')
for i, j in sorted(keep):
    (x0, y0), (x1, y1) = P[i], P[j]
    if abs(x1 - x0) > W / 2: x1 += W if x1 < x0 else -W
    n = math.ceil(math.dist((x0, y0), (x1, y1)) / MAX_SEG)
    prev = sea_node[i]
    for t in range(1, n):
        x = round(x0 + (x1 - x0) * t / n) % W; y = round(y0 + (y1 - y0) * t / n)
        p = int(ids[y, x])
        if p not in seas: x, y = int(round(P[i][0])), int(round(P[i][1])); p = int(ids[y, x])
        cur = node(p, x, y, 'sea'); conns.append((prev, cur)); prev = cur
    conns.append((prev, sea_node[j]))
for p, hx, hy, ap, harbor_water in harbors:
    h = node(p, harbor_water[0], harbor_water[1], 'harbor')
    si = approach_idx.get(ap)
    if si is None: si = int(tree.query(ap)[1])
    conns.append((min(h, sea_node[si]), max(h, sea_node[si])))
conns = sorted({(min(a_, b_), max(a_, b_)) for a_, b_ in conns if a_ != b_})

# bridge sea fragments cut off by pixels to the nearest node outside them, like vanilla's long shortcut edges
parent = list(range(len(nodes)))
for a_, b_ in conns: parent[find(a_)] = find(b_)
groups = defaultdict(list)
for u in range(len(nodes)): groups[find(u)].append(u)
main = max(groups.values(), key=len)
main_sea = [u for u in main if nodes[u][3] == 'sea']
mtree, marr = cKDTree([nodes[u][1:3] for u in main_sea]), np.array(main_sea)
bridged = []
for g in groups.values():
    if g is main: continue
    sea_g = [u for u in g if nodes[u][3] == 'sea']
    if not sea_g: continue
    d, j = mtree.query([nodes[u][1:3] for u in sea_g])
    k = int(np.argmin(d)); a_, b_ = sea_g[k], int(marr[j[k]])
    conns.append((min(a_, b_), max(a_, b_))); bridged.append('x%06X->x%06X (%dpx)' % (nodes[a_][0], nodes[b_][0], d[k]))
print('bridged fragments:', bridged)

sea_idx = [u for u in range(len(nodes)) if nodes[u][3] == 'sea']
hubs, skipped_hubs = sea_hub_bridges([nodes[u][1:3] for u in sea_idx])
for prov, x, y, links in hubs:
    h = node(prov, x, y, 'sea_from_spline')
    conns += [(sea_idx[j], h) for j in links]
conns.sort()

if update:
    fresh = nodes
    nodes, conns = read_network(network_path)
    old_sea = [u for u, n in enumerate(nodes) if n[3] == 'sea']
    pts = np.array([nodes[u][1:3] for u in old_sea], float); tree = cKDTree(pts)
    have_harbor = {n[0] for n in nodes if n[3] == 'harbor'}
    have_bridge = {n[1:3] for n in nodes if n[3] == 'sea_from_spline'}
    added = defaultdict(int)
    for prov, x, y, typ in fresh:
        if typ == 'harbor' and prov not in have_harbor: links = nearest_clear(x, y, pts, tree, 1) or [int(tree.query((x, y))[1])]
        elif typ == 'sea_from_spline' and (x, y) not in have_bridge: links = nearest_clear(x, y, pts, tree, HUB_LINKS)
        else: continue
        if not links: continue
        nodes.append((prov, x, y, typ))
        conns += [(old_sea[j], len(nodes) - 1) for j in links]
        added[typ] += 1
    print(f'update: added {dict(added)} to {network_path}')

write_network(network_path, nodes, conns)

# --- validation report + preview
adj = defaultdict(set)
for a_, b_ in conns: adj[a_].add(b_); adj[b_].add(a_)
seen, comps, small, done = set(), [], [], set()
for s in range(len(nodes)):
    if s in seen: continue
    st, c = [s], 0; seen.add(s)
    while st:
        u = st.pop(); c += 1
        for v in adj[u]:
            if v not in seen: seen.add(v); st.append(v)
    comps.append(c)
    if c < 50: small.append(sorted({'x%06X' % nodes[u][0] for u in range(len(nodes)) if u in seen and u not in done}))
    done |= seen - done
covered = {n[0] for n in nodes if n[3] == 'sea'}
bad = []
for province, x, y, typ in nodes:
    pixel = int(ids[y, x])
    if typ in ('sea', 'sea_from_spline'):
        if province not in seas or pixel != province: bad.append((province, x, y, typ))
    elif typ == 'harbor':
        # Harbor province is coastal land; the node coordinate itself must be navigable water.
        if province in seas or province in lakes or province in impassable or province not in state_of or pixel not in seas or pixel in impassable:
            bad.append((province, x, y, typ))
    else:
        bad.append((province, x, y, typ))
lines = [
    f'nodes {len(nodes)} (sea {sum(n[3] == "sea" for n in nodes)}, harbor {sum(n[3] == "harbor" for n in nodes)}), connections {len(conns)}',
    f'graph components {len(comps)}: {sorted(comps, reverse=True)[:10]}',
    f'small isolated components (provinces): {small}',
    f'navigable seas without a node: {["x%06X" % s for s in nav_ids if int(s) not in covered]}',
    f'nodes whose pixel/type disagrees with provinces.png: {len(bad)}',
    f'states with port= whose port province has no harbor: '
    f'{sorted(s for s, p in port_of.items() if p not in {h[0] for h in harbors})}',
] + [f'skipped coastal provinces ({k}): {" ".join("x%06X" % p for p in v)}' for k, v in skipped.items()]
out.mkdir(parents=True, exist_ok=True)
(out / 'report.txt').write_text('\n'.join(lines) + '\n', encoding='utf-8')
print('\n'.join(lines))

S = 4
img = np.full((H // S, W // S, 3), 30, np.uint8)
img[land[::S, ::S]] = (110, 110, 110)
img[nav[::S, ::S]] = (25, 55, 95)
pv = Image.fromarray(img).resize((W // 2, H // 2), Image.NEAREST)
from PIL import ImageDraw
d = ImageDraw.Draw(pv)
for a_, b_ in conns:
    (x0, y0), (x1, y1) = nodes[a_][1:3], nodes[b_][1:3]
    if abs(x1 - x0) > W / 2: continue
    col = (255, 200, 0) if 'harbor' in (nodes[a_][3], nodes[b_][3]) else (120, 220, 255)
    d.line([(x0 / 2, y0 / 2), (x1 / 2, y1 / 2)], fill=col, width=1)
pv.save(out / 'preview.png')
