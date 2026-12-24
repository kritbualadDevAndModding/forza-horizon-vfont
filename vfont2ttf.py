#!/usr/bin/env python3
"""
vfont2ttf.py - convert Forza Horizon .vfont (+ .vfont0) files to a TrueType font

    pip install fonttools numpy
    python vfont2ttf.py Horizon_A.vfont                 -> Horizon_A.ttf     (FH4/FH5/FH6: .vfont0 must sit next to it)
    python vfont2ttf.py Anthem_A.vfont Anthem_A.ttf     (FH2 / FH3: single file)

Supported layouts (auto-detected): FH2 (0xC0 header), FH3 (0xCC header), FH4/FH5 (0xC4 + .vfont0), FH6 (0xC8 + .vfont0).

How the outline is recovered
  A glyph is a triangle mesh: a solid "fill" part (vertices with value 1.0) shrunk by about half a fringe width,
  surrounded by anti-alias fringe quads whose vertices carry +b (inside) / -b (outside). The real glyph edge is
  where b crosses 0. Every fill-polygon vertex is moved to that zero crossing, then the boundary of the fill
  triangles is traced into closed contours. Curves come out as short straight segments (it is a polyline font).

Options:  --upm N (units per em of the TTF, default: the font's own)   --name "Family Name"
Result quality: very good on straight and gently curved shapes; a few glyphs (e.g. @ g) may show small spikes.
"""
import argparse, collections, math, os, struct, sys

try:
    import numpy as np
    from fontTools.fontBuilder import FontBuilder
    from fontTools.pens.ttGlyphPen import TTGlyphPen
    from fontTools.feaLib.builder import addOpenTypeFeaturesFromString
except ImportError:
    sys.exit("needs:  pip install fonttools numpy")


# ------------------------------------------------------------------------------------------ reading
class Font:
    pass


def read_vfont(path):
    d = open(path, 'rb').read()
    f = Font()
    f.name = d[:0x78].split(b'\0')[0].decode('ascii', 'ignore') or os.path.splitext(os.path.basename(path))[0]
    c16, k16 = struct.unpack_from('<HH', d, 0x80)
    glyphs = []
    f.kern = []
    f.asc = f.desc = None
    if c16 and len(d) == 0xC8 + c16 * 36 + k16 * 12 + 12:
        f.kind, H, stride, cnt, nk = 'fh6', 0xC8, 36, c16, k16
    elif c16 and len(d) == 0xC4 + c16 * 28 + k16 * 12 + 12:
        f.kind, H, stride, cnt, nk = 'fh4', 0xC4, 28, c16, k16
    else:
        f.kind = None
    if f.kind in ('fh4', 'fh6'):
        mp = path + '0'
        if not os.path.exists(mp):
            sys.exit("missing %s (the .vfont0 must be next to the .vfont)" % mp)
        v0 = open(mp, 'rb').read()
        for i in range(cnt):
            if f.kind == 'fh6':
                cp, adv, _t, _d, nv, ni, off = struct.unpack_from('<IfffHHI', d, H + i * stride)
            else:
                cp, adv, nv, ni, off = struct.unpack_from('<IfHHI', d, H + i * stride)
            bc, bnv, bni = struct.unpack_from('<III', v0, off)
            if (bc, bnv, bni) != (cp, nv, ni):
                sys.exit("glyph U+%04X: mesh block does not match the table" % cp)
            v = np.frombuffer(v0, '<f2', nv * 4, off + 12).reshape(nv, 4).astype(np.float64)
            ix = np.frombuffer(v0, '<u2', ni, off + 12 + nv * 8).astype(np.int64)
            glyphs.append((cp, adv, v, ix))
        f.kern = [struct.unpack_from('<IIf', d, H + cnt * stride + i * 12) for i in range(nk)]
        f.upm_hdr = struct.unpack_from('<i', d, 0xBC)[0]
        f.asc, f.desc = struct.unpack_from('<ii', d, 0x98)
    else:
        cnt = struct.unpack_from('<I', d, 0x80)[0]
        nk = struct.unpack_from('<I', d, 0x8C)[0]
        for H in (0xC0, 0xCC):
            try:
                recs = [struct.unpack_from('<IfIIIII', d, H + i * 28) for i in range(cnt)]
            except struct.error:
                continue
            if H + cnt * 28 + nk * 12 + 4 + cnt * 12 + sum(r[2] * 8 + r[3] * 2 for r in recs) == len(d):
                break
        else:
            sys.exit("unrecognised .vfont layout (not FH2, FH3, FH4/FH5 or FH6)")
        f.kind = 'fh2' if H == 0xC0 else 'fh3'
        p = H + cnt * 28
        f.kern = [struct.unpack_from('<IIf', d, p + i * 12) for i in range(nk)]
        p += nk * 12 + 4
        for cp, adv, nv, ni, *_ in recs:
            p += 12
            v = np.frombuffer(d, '<f2', nv * 4, p).reshape(nv, 4).astype(np.float64)
            p += nv * 8
            ix = np.frombuffer(d, '<u2', ni, p).astype(np.int64)
            p += ni * 2
            glyphs.append((cp, adv, v, ix))
        if f.kind == 'fh2':
            f.upm_hdr = struct.unpack_from('<i', d, 0xBC)[0]
            f.asc, f.desc = struct.unpack_from('<ii', d, 0x9C)
        else:
            f.upm_hdr = struct.unpack_from('<i', d, 0xC4)[0]
            f.asc, f.desc = struct.unpack_from('<ii', d, 0xA0)      # guessed positions for FH3
    f.glyphs = glyphs
    return f


# ------------------------------------------------------------------------------------------ outline recovery
def glyph_contours(v, idx, upm):
    """-> list of closed polygons [(x, y), ...] in font units (TrueType orientation)."""
    if len(v) == 0 or len(idx) == 0:
        return []
    v = v.copy()
    v[:, 0] = np.abs(v[:, 0])
    fill = v[:, 3] == 1.0
    alltris = idx.reshape(-1, 3)
    tris = [t for t in alltris if fill[t].all()]
    key = lambda i: (round(v[i, 0], 3), round(v[i, 1], 3))
    q = lambda x, y: (int(round((x - 0.5) * upm)), int(round(y * upm)))

    # zero crossing of the fringe field along every inner->outer edge, per fill-polygon vertex
    cand = collections.defaultdict(dict)
    for t in alltris:
        if fill[t].any():
            continue
        for x, y in ((0, 1), (1, 2), (2, 0)):
            a_, b_ = t[x], t[y]
            if v[a_, 3] > 0 > v[b_, 3]:
                i, o = a_, b_
            elif v[b_, 3] > 0 > v[a_, 3]:
                i, o = b_, a_
            else:
                continue
            L = math.hypot(v[o, 0] - v[i, 0], v[o, 1] - v[i, 1])
            tt = v[i, 3] / (v[i, 3] - v[o, 3])
            p = (v[i, 0] + tt * (v[o, 0] - v[i, 0]), v[i, 1] + tt * (v[o, 1] - v[i, 1]))
            cand[key(i)][(round(v[o, 0], 3), round(v[o, 1], 3))] = (L, p)
    M = {}
    for k, dct in cand.items():
        mn = min(L for L, _ in dct.values())
        sel = [p for L, p in dct.values() if L <= mn * 1.3]
        M[k] = (sum(p[0] for p in sel) / len(sel), sum(p[1] for p in sel) / len(sel))
    P = [q(*M.get(key(i), (v[i, 0], v[i, 1]))) for i in range(len(v))]

    T = []
    for t in tris:
        a, b, c = [P[i] for i in t]
        ar = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
        if ar == 0:
            continue
        T.append((a, b, c) if ar > 0 else (a, c, b))
    pts = set(p for t in T for p in t)

    def split(a, b):                       # insert vertices that lie on an edge (T-junctions)
        out = []
        dx, dy = b[0] - a[0], b[1] - a[1]
        L = dx * dx + dy * dy
        for p in pts:
            if p == a or p == b:
                continue
            cr = (p[0] - a[0]) * dy - (p[1] - a[1]) * dx
            if abs(cr) <= 2.0 * upm / 1000.0 * math.sqrt(L):
                t = ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / L
                if 0 < t < 1:
                    out.append((t, p))
        out.sort()
        return [a] + [p for _, p in out] + [b]

    E = collections.Counter()
    for a, b, c in T:
        for s_, e_ in ((a, b), (b, c), (c, a)):
            ch = split(s_, e_)
            for i in range(len(ch) - 1):
                E[(ch[i], ch[i + 1])] += 1
    edges = []
    for (a, b), n in list(E.items()):
        k = n - E.get((b, a), 0)
        if k > 0:
            edges += [(a, b)] * k
    out = collections.defaultdict(list)
    for a, b in edges:
        out[a].append(b)

    loops = []
    while any(out.values()):
        start = next(k for k, vv in out.items() if vv)
        loop = [start]
        cur = start
        prev = None
        while True:
            nxt = out[cur]
            if not nxt:
                break
            if len(nxt) > 1 and prev is not None:
                ang0 = math.atan2(cur[1] - prev[1], cur[0] - prev[0])

                def turn(n):
                    a = math.atan2(n[1] - cur[1], n[0] - cur[0]) - ang0
                    return (a + math.pi) % (2 * math.pi) - math.pi
                n = max(nxt, key=turn)
            else:
                n = nxt[0]
            nxt.remove(n)
            prev, cur = cur, n
            if cur == start:
                break
            loop.append(cur)
        if len(loop) >= 3:
            loops.append(loop)

    res = []
    for lp in loops:
        ch = True
        while ch and len(lp) > 3:
            ch = False
            new = []
            n = len(lp)
            for i in range(n):
                a, b, c = lp[i - 1], lp[i], lp[(i + 1) % n]
                if b == a or (b[0] - a[0]) * (c[1] - b[1]) - (b[1] - a[1]) * (c[0] - b[0]) == 0:
                    ch = True
                    continue
                new.append(b)
            lp = new
        if len(lp) >= 3:
            res.append(lp[::-1])           # interior was on the left -> reverse for TrueType
    return res



# ------------------------------------------------------------------------------------------ curve recovery
# Curved parts are stored Loop-Blinn style: every fringe vertex carries (a, b) and the glyph edge is the
# parabola b = a^2 (straight parts: a = 0, edge at b = 0). Triangles whose vertices have a negative x are
# "flagged": the fill lies on the other side of the curve. Each fringe triangle gives one exact arc
# (a quadratic Bezier or a line); the arcs are chained into closed contours.
def tri_segments(v, idx):
    neg=np.signbit(v[:,0])
    v=v.copy(); v[:,0]=np.abs(v[:,0])
    segs=[]
    for t in idx.reshape(-1,3):
        if len({int(k) for k in t})<3: continue
        V=v[t]; P=V[:,:2]; a=V[:,2]; b=V[:,3]
        if (b==1.0).all(): continue
        if (b>0).all() and np.abs(a).max()<1e-6: continue
        if (b<=0).all() and np.abs(a).max()<1e-6: continue
        A=np.c_[P,np.ones(3)]
        if abs(np.linalg.det(A))<1e-12: continue
        curved=np.abs(a).max()>1e-6
        if curved:
            C=np.linalg.solve(A,np.c_[a,b])          # (x,y,1)->(a,b)
            Mx=C[:2].T; c0=C[2]; det=np.linalg.det(Mx)
            if abs(det)<1e-12: continue
            inv=np.linalg.inv(Mx)
            toxy=lambda ab: tuple(inv@(np.asarray(ab,float)-c0))
        else:
            Mx=None
        if not curved:
            cr=[]
            for i,j in ((0,1),(1,2),(2,0)):
                if (b[i]>0)!=(b[j]>0):
                    tt=b[i]/(b[i]-b[j]); cr.append(tuple(P[i]+tt*(P[j]-P[i])))
            if len(cr)!=2: continue
            p0,p1=cr; g=np.linalg.solve(A,b)[:2]
            if (p1[0]-p0[0])*g[1]-(p1[1]-p0[1])*g[0]<0: p0,p1=p1,p0
            segs.append(('L',p0,p1))
        else:
            ab=np.c_[a,b]; roots=[]
            for i,j in ((0,1),(1,2),(2,0)):
                da=a[j]-a[i]; db=b[j]-b[i]
                qa=-da*da; qb=db-2*a[i]*da; qc=b[i]-a[i]**2
                if abs(qa)<1e-12:
                    if abs(qb)<1e-12: continue
                    ss=[-qc/qb]
                else:
                    disc=qb*qb-4*qa*qc
                    if disc<0: continue
                    r=math.sqrt(disc); ss=[(-qb+r)/(2*qa),(-qb-r)/(2*qa)]
                for s in ss:
                    if -1e-9<=s<=1+1e-9: roots.append(a[i]+s*da)
            roots=sorted(roots)
            ded=[]
            for r in roots:
                if not ded or abs(r-ded[-1])>1e-7: ded.append(r)
            def inside(q):
                # barycentric in ab space
                T=np.array([[ab[0,0]-ab[2,0],ab[1,0]-ab[2,0]],[ab[0,1]-ab[2,1],ab[1,1]-ab[2,1]]])
                if abs(np.linalg.det(T))<1e-12: return False
                l=np.linalg.solve(T,np.array([q[0]-ab[2,0],q[1]-ab[2,1]]))
                return l[0]>=-1e-6 and l[1]>=-1e-6 and l[0]+l[1]<=1+1e-6
            for a1,a2 in zip(ded[:-1],ded[1:]):
                am=(a1+a2)/2
                if not inside((am,am*am)): continue
                e0=toxy((a1,a1*a1)); e1=toxy((a2,a2*a2)); ctl=toxy(((a1+a2)/2,a1*a2))
                if (det<0)!=bool(neg[t].sum()>=2): e0,e1=e1,e0     # flagged (negative-x) triangles have the fill on the other side
                segs.append(('Q',e0,ctl,e1))
    return segs



def chain(segs, tol=0.004):
    """connect segments (already oriented inner-on-left) into closed loops. returns (loops, ok)"""
    cl=[]
    def snap(p):
        for c in cl:
            if abs(c[0]-p[0])<=tol and abs(c[1]-p[1])<=tol: return c
        cl.append((float(p[0]),float(p[1]))); return cl[-1]
    S=[]
    for s in segs:
        p0=snap(s[1]); p1=snap(s[-1])
        if p0 is p1: continue
        S.append((p0,p1,s))
    out=collections.defaultdict(list)
    for k,(p0,p1,s) in enumerate(S): out[id(p0)].append(k)
    used=[False]*len(S); loops=[]; ok=True
    for k in range(len(S)):
        if used[k]: continue
        loop=[]; cur=k; start=S[k][0]
        while True:
            used[cur]=True; loop.append(S[cur])
            end=S[cur][1]
            if end is start: break
            nxt=[j for j in out[id(end)] if not used[j]]
            if not nxt: ok=False; break
            cur=nxt[0]
        if ok or True: loops.append(loop)
    return loops, ok


def glyph_paths(v, idx, upm, tol_em=0.004):
    """-> (loops, ok). loops: list of closed paths, each a list of ('L', p0, p1) / ('Q', p0, c, p1) in font units,
    TrueType orientation (fill on the right)."""
    if len(v) == 0 or len(idx) == 0:
        return [], True
    segs = tri_segments(v, idx)
    loops, ok = chain(segs, tol_em)
    out = []
    conv = lambda p: (int(round((p[0] - 0.5) * upm)), int(round(p[1] * upm)))
    for lp in loops:
        path = []
        for p0, p1, s in lp:                       # reverse the whole loop for TrueType
            if s[0] == 'L':
                path.append(('L', conv(p1), conv(p0)))
            else:
                path.append(('Q', conv(p1), conv(s[2]), conv(p0)))
        path.reverse()
        clean = []
        for sg in path:
            if sg[0] == 'Q' and (sg[2] == sg[1] or sg[2] == sg[3]):
                sg = ('L', sg[1], sg[3])
            if sg[1] == sg[-1]:
                continue
            clean.append(sg)
        if len(clean) >= 2:
            out.append(clean)
    return out, ok


def draw_path(pen, loops):
    for lp in loops:
        pen.moveTo(lp[0][1])
        for sg in lp:
            if sg[0] == 'L':
                pen.lineTo(sg[2])
            else:
                pen.qCurveTo(sg[2], sg[3])
        pen.closePath()

# ------------------------------------------------------------------------------------------ build TTF
def build_ttf(f, out_path, upm, family, polygon=False):
    fallback = []
    order = ['.notdef']
    glyf, hmtx, cmap = {}, {}, {}
    notdef_done = False
    bounds = {}
    for cp, adv, v, ix in f.glyphs:
        pen = TTGlyphPen(None)
        loops, ok = ([], True) if polygon else glyph_paths(v, ix, upm)
        if polygon or not ok or (len(v) and not loops):     # fallback: polygon outline from the fill triangles
            for lp in glyph_contours(v, ix, upm):
                pen.moveTo(lp[0])
                for p in lp[1:]:
                    pen.lineTo(p)
                pen.closePath()
            if not polygon:
                fallback.append(cp)
        else:
            draw_path(pen, loops)
        gl = pen.glyph()
        w = int(round(adv * upm))
        if cp < 0x20:                                   # placeholder boxes -> .notdef (first one only)
            if not notdef_done:
                glyf['.notdef'] = gl
                hmtx['.notdef'] = (w, 0)
                notdef_done = True
            continue
        name = 'uni%04X' % cp
        order.append(name)
        glyf[name] = gl
        hmtx[name] = (w, 0)
        cmap[cp] = name
    if '.notdef' not in glyf:
        glyf['.notdef'] = TTGlyphPen(None).glyph()
        hmtx['.notdef'] = (upm // 2, 0)
    fb = FontBuilder(upm, isTTF=True)
    fb.setupGlyphOrder(order)
    fb.setupCharacterMap(cmap)
    fb.setupGlyf(glyf)
    table = fb.font['glyf']
    for k in list(hmtx):
        g = table[k]
        if g.numberOfContours:
            g.recalcBounds(table)
            hmtx[k] = (hmtx[k][0], g.xMin)
            bounds[k] = (g.yMin, g.yMax)
    fb.setupHorizontalMetrics(hmtx)
    scale = upm / float(f.upm_hdr or upm)
    asc = int(round((f.asc or 0.95 * f.upm_hdr) * scale)) if f.asc else int(upm * 0.95)
    desc = int(round((f.desc or 0.25 * f.upm_hdr) * scale)) if f.desc else int(upm * 0.25)
    cap = bounds.get('uni0048', (0, 0))[1]
    xh = bounds.get('uni0078', (0, 0))[1]
    fb.setupHorizontalHeader(ascent=asc, descent=-desc)
    ps = ''.join(ch for ch in family if ch.isalnum()) or 'Font'
    fb.setupNameTable({'familyName': family, 'styleName': 'Regular',
                       'uniqueFontIdentifier': '%s;vfont2ttf;Regular' % ps,
                       'fullName': family, 'psName': ps + '-Regular', 'version': 'Version 1.000'})
    fb.setupOS2(sTypoAscender=asc, sTypoDescender=-desc, sTypoLineGap=0, usWinAscent=asc, usWinDescent=desc,
                sCapHeight=cap, sxHeight=xh, fsType=0, fsSelection=0x00C0, usWeightClass=400, version=4)
    fb.setupPost()
    lines = []
    for l, r, val in f.kern:
        if l in cmap and r in cmap and round(val * upm) != 0:
            lines.append('pos %s %s %d;' % (cmap[l], cmap[r], round(val * upm)))
    if lines:
        fea = 'languagesystem DFLT dflt;\nlanguagesystem latn dflt;\nfeature kern {\n' + '\n'.join(lines) + '\n} kern;\n'
        addOpenTypeFeaturesFromString(fb.font, fea)
    fb.save(out_path)
    if fallback:
        print("note: %d glyph(s) used the polygon fallback: %s" % (len(fallback), ', '.join('U+%04X' % c for c in fallback)))
    return len(order), len(lines)


def main():
    ap = argparse.ArgumentParser(description="Forza .vfont (+ .vfont0) -> TTF")
    ap.add_argument('input')
    ap.add_argument('output', nargs='?')
    ap.add_argument('--upm', type=int, help="units per em of the TTF (default: the font's own)")
    ap.add_argument('--polygon', action='store_true', help="old method: straight-segment outlines only (no curves)")
    ap.add_argument('--name', help="family name (default: name stored in the file)")
    a = ap.parse_args()
    f = read_vfont(a.input)
    upm = a.upm or f.upm_hdr or 1000
    out = a.output or os.path.splitext(a.input)[0] + '.ttf'
    family = a.name or f.name.replace('_', ' ')
    print("layout %s, %d glyphs, %d kerning pairs, units per em %d" % (f.kind.upper(), len(f.glyphs), len(f.kern), upm))
    n, k = build_ttf(f, out, upm, family, a.polygon)
    print("wrote %s: %d glyphs, %d kerning pairs" % (out, n, k))


if __name__ == '__main__':
    main()
