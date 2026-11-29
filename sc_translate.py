#!/usr/bin/env python3
"""
sc_translate.py - turn one decoded Inventor part (il_decode.py output) into a SolidCraft design.

  python sc_translate.py <decoded out dir> <dest.sc> [--name "Part Name"] [--keep-scripts DIR]

Builds, in order:
  1. every named Inventor parameter (user + model d#), with its real expression when that
     expression re-evaluates to the decoded value, otherwise the exact value;
  2. every 2D sketch on its exact plane: points, lines, circles, arcs, ellipses, the geometric
     constraints SolidCraft has, and the dimensions driven by the parameters;
  3. the feature timeline (Extrude, Revolve) when every solid feature of the part is supported.
Then it checks the native result against the exact solid (InventorLoader's ACIS->STEP) by
volume and bounding box. If the native build is missing or does not match, the design is
rebuilt as: exact STEP body + all parameters + all sketches, so nothing is lost.
Writes <dest>.report.json next to the design.
"""
import argparse, json, math, os, re, shutil, subprocess, sys, tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from tool_paths import freecadcmd, solidcraft_cli
SC_CLI = solidcraft_cli()
CM = 10.0  # Inventor internal length unit is cm
UNIT_MM = {'mm': 1.0, 'cm': 10.0, 'm': 1000.0, 'in': 25.4, 'inch': 25.4, 'ft': 304.8, 'um': 0.001}
UNIT_DEG = {'°': 1.0, 'deg': 1.0, 'rad': 180.0 / math.pi, 'grad': 0.9}
NATIVE_FEATURES = {'Extrude', 'Revolve', 'Fillet', 'Chamfer', 'Mirror', 'Hole'}
IGNORED_FEATURES = {'Reference'}   # base bodies; only matter when nothing else exists


# ----------------------------------------------------------------------------- helpers
def ref(v):
    return v.get('ref') if isinstance(v, dict) else None


def vec(v):
    return [float(x) for x in v] if isinstance(v, (list, tuple)) else None


def mm(v):
    return round(float(v) * CM, 6)


def parse_matrix(s):
    m = re.search(r'm=\[\[(.*)\]\]', s or '')
    if not m:
        return None
    rows = [[float(x) for x in r.split(',')] for r in m.group(1).split('],[')]
    return rows if len(rows) >= 3 else None


def parse_quantity(text):
    """'25mm' / '0.125in' / '90°' / '1' -> (number in mm|deg|plain, kind, display_unit)."""
    if text is None:
        return None, None, None
    t = str(text).strip()
    m = re.match(r'^([-+]?[\d.]+(?:[eE][-+]?\d+)?)\s*([A-Za-z°]*)$', t)
    if not m:
        return None, None, None
    num, unit = float(m.group(1)), m.group(2)
    if unit in UNIT_MM:
        return num * UNIT_MM[unit], 'length', unit
    if unit in UNIT_DEG:
        return num * UNIT_DEG[unit], 'angle', 'deg' if unit == '°' else unit
    if unit in ('', 'ul'):
        return num, 'plain', ''
    return None, None, unit


def sc_literal(text):
    """Inventor value text -> SolidCraft expression literal ('0.125in' -> '0.125 in')."""
    v, kind, unit = parse_quantity(text)
    if v is None:
        return None
    num = re.match(r'^([-+]?[\d.]+(?:[eE][-+]?\d+)?)', str(text).strip()).group(1)
    if kind == 'plain':
        return num
    return f'{num} {unit}'


EXPR_TOKEN = re.compile(r'\s*(?:(?P<num>\d+\.?\d*(?:[eE][-+]?\d+)?|\.\d+)\s*(?P<unit>mm|cm|m|in|ft|°|deg|rad|ul)?(?![A-Za-z_])|(?P<id>[A-Za-z_][A-Za-z0-9_]*)|(?P<op>[-+*/^(),;]))')
FUNCS = {'sin': lambda x: math.sin(math.radians(x)), 'cos': lambda x: math.cos(math.radians(x)),
         'tan': lambda x: math.tan(math.radians(x)), 'sqrt': math.sqrt, 'abs': abs,
         'ceil': math.ceil, 'floor': math.floor, 'round': round, 'min': min, 'max': max}


def translate_expr(expr, values):
    """Inventor expression -> (SolidCraft expression, numeric value in mm/deg) or (None, None)."""
    if not expr:
        return None, None
    pos, py, sc, idents = 0, [], [], set()
    s = expr.strip()
    while pos < len(s):
        m = EXPR_TOKEN.match(s, pos)
        if not m or m.end() == pos:
            return None, None
        pos = m.end()
        if m.group('num'):
            n, u = m.group('num'), m.group('unit') or ''
            f = float(n)
            if u in UNIT_MM:
                py.append(repr(f * UNIT_MM[u])); sc.append(f'{n} {u}')
            elif u in UNIT_DEG:
                py.append(repr(f * UNIT_DEG[u])); sc.append(f'{n} deg' if u == '°' else f'{n} {u}')
            else:
                py.append(repr(f)); sc.append(n)
        elif m.group('id'):
            name = m.group('id')
            if name in FUNCS:
                py.append(f'F["{name}"]'); sc.append(name)
            elif name.upper() == 'PI':
                py.append(repr(math.pi)); sc.append('pi')
            elif name in values:
                py.append(repr(values[name])); sc.append(name); idents.add(name)
            else:
                return None, None
        else:
            op = m.group('op')
            py.append('**' if op == '^' else (',' if op == ';' else op))
            sc.append('^' if op == '^' else (',' if op == ';' else op))
    try:
        val = eval(' '.join(py), {'__builtins__': {}}, {'F': FUNCS})
    except Exception:
        return None, None
    return ' '.join(sc).replace('( ', '(').replace(' )', ')'), float(val), idents


# ------------------------------------------------------------------------ the translator
class Part:
    def __init__(self, out_dir):
        path = os.path.join(out_dir, 'part.dc.json')
        with open(path, encoding='utf-8') as f:
            self.N = {n['index']: n for n in json.load(f)}
        self.step = os.path.join(out_dir, 'part.step')
        self.notes = []
        self.cmds = []
        # sketch curves some feature's profile uses (by associative id): projected / reference
        # geometry among them bounds regions, the rest of it is only a reference
        self.profile_ais = {n['props']['entityAI'] for n in self.N.values()
                            if isinstance(n.get('props'), dict) and n['props'].get('entityAI') is not None}

    def node(self, r):
        return self.N.get(r) if r is not None else None

    def by_type(self, t):
        return [n for n in self.N.values() if n.get('type') == t]

    # .................................................................. parameters
    def parameters(self):
        params = [n for n in self.by_type('Parameter') if n.get('name') and not n['name'].startswith('RDxVar')]
        info = {}
        # SolidCraft names: letters, digits, _ and a leading letter ("iFeature1:1:insertOD" -> "iFeature1_1_insertOD")
        # keyed by the parameter's record: a file can hold two parameters of the same name (one
        # left from a deleted feature), and features refer to their own record
        self.safe_name = {}
        for p in params:
            safe = re.sub(r'\W', '_', p['name'])
            if not safe[:1].isalpha():
                safe = 'p_' + safe
            while safe in self.safe_name.values():
                safe += '_'
            self.safe_name[p['index']] = safe
        for p in params:
            v, kind, unit = parse_quantity(p.get('value'))
            info[self.safe_name[p['index']]] = {'node': p, 'value': v, 'kind': kind, 'unit': unit}
        values = {k: i['value'] for k, i in info.items() if i['value'] is not None}
        resolved, out, pending = {}, [], dict(info)
        # emit in dependency order; expressions that do not re-evaluate to the decoded value
        # (e.g. constants Inventor typed in another unit) fall back to the exact value
        for _ in range(len(pending) + 2):
            progressed = False
            for name in list(pending):
                i = pending[name]
                lit = sc_literal(i['node'].get('value'))
                expr_txt = i['node'].get('expr')
                choice = None
                tr = translate_expr(expr_txt, values) if expr_txt else (None, None)
                if tr and tr[0] is not None and i['value'] is not None:
                    sc_expr, val, idents = tr
                    if not (idents - set(resolved)) and abs(val - i['value']) <= 1e-6 * max(1.0, abs(i['value'])):
                        choice = sc_expr if idents else (lit or sc_expr)
                    elif idents - set(resolved):
                        continue   # wait for what it references
                if choice is None:
                    if lit is None:
                        self.notes.append(f'parameter {name}: unreadable value {i["node"].get("value")!r}')
                        del pending[name]
                        continue
                    if expr_txt and tr and tr[0] is not None and tr[1] is not None:
                        self.notes.append(f'parameter {name}: expression "{expr_txt}" gives {tr[1]:g}, '
                                          f'decoded value {i["node"].get("value")} - used the value')
                    choice = lit
                out.append((name, choice))
                resolved[name] = choice
                del pending[name]
                progressed = True
            if not pending or not progressed:
                break
        for name, i in pending.items():          # circular or unresolved: exact values
            lit = sc_literal(i['node'].get('value'))
            if lit:
                out.append((name, lit))
                self.notes.append(f'parameter {name}: expression "{i["node"].get("expr")}" unresolved - used the value')
        self.literals = {}
        for name, i in info.items():
            lit = sc_literal(i['node'].get('value'))
            if lit:
                self.literals[name] = lit
        for name, expr in out:
            prm = {'name': name, 'expression': expr}
            if info.get(name, {}).get('kind') == 'plain':
                prm['unit'] = ''          # a count / ratio (Inventor "ul"), not a length
            self.cmds.append({'command': 'parameters.add', 'params': prm})
        self.param_names = {n for n, _ in out}
        self.values = values
        return len(out)

    def param_expr(self, r):
        p = self.node(r)
        if not p:
            return None
        safe = getattr(self, 'safe_name', {}).get(p.get('index'))
        if safe and safe in getattr(self, 'param_names', ()):
            return safe
        return sc_literal(p.get('value'))

    # ...................................................................... sketches
    def ai_of(self, n):
        nx = self.node(ref(n['props'].get('next')))
        hops = 0
        while nx is not None and hops < 6:
            if nx.get('type') == 'FxAttrStyles':
                return nx['props'].get('associativeID')
            nx = self.node(ref(nx['props'].get('next')))
            hops += 1
        return None

    MAX_CONSTRAINED_CURVES = 2000
    SKETCH_GEOMETRY = {'Point2D', 'Line2D', 'Circle2D', 'Ellipse2D', 'BSplineCurve2D', 'Spline2D', 'OffsetSpline2D'}

    def is_construction(self, e):
        f2 = e['props'].get('flags2') if isinstance(e['props'].get('flags2'), int) else 0
        return bool(e.get('construction')) or bool(f2 & 0x04080000) or \
            (bool(f2 & 0x40) and self.ai_of(e) not in self.profile_ais)

    def sketch(self, sk):
        """emit one Sketch2D; returns {'name', 'ai': {associativeID: sc curve id}, 'normal'}."""
        p = sk['props']
        tr = self.node(ref(p.get('transformation')))
        m = parse_matrix(tr['props'].get('transformation') if tr else '')
        if m is None:
            self.notes.append(f'sketch {sk.get("name")}: no placement - skipped')
            return None
        origin = [round(m[0][3], 6), round(m[1][3], 6), round(m[2][3], 6)]
        xd = [m[0][0], m[1][0], m[2][0]]
        yd = [m[0][1], m[1][1], m[2][1]]
        normal = [xd[1] * yd[2] - xd[2] * yd[1], xd[2] * yd[0] - xd[0] * yd[2], xd[0] * yd[1] - xd[1] * yd[0]]
        name = sk.get('name') or f'Sketch_{sk["index"]}'
        self.cmds.append({'command': 'sketch.create',
                          'params': {'plane': {'origin': origin, 'x_dir': xd, 'y_dir': yd}, 'name': name}})
        ents = [self.node(ref(e)) for e in p.get('entities') or []]
        ents = [e for e in ents if e]
        # the sketch's own list misses entities that sit in groups (blocks, inserted DXF,
        # patterns): take every geometry / constraint / dimension node that belongs to it
        listed = {e['index'] for e in ents}
        ents += sorted((n for n in self.N.values()
                        if n['index'] not in listed and ref((n.get('props') or {}).get('sketch')) == sk['index']
                        and (n.get('type') in self.SKETCH_GEOMETRY or str(n.get('type')).startswith(('Geometric_', 'Dimension_')))),
                       key=lambda n: n['index'])
        sc_id, ai_map, counters = {}, {}, {'c': 0, 'a': 0, 'e': 0, 'l': 0}
        splines = {}                                     # sid -> (poles mm, degree, knots, weights)
        unsupported = 0

        def pid(r):
            return sc_id.get(r) if r in sc_id and sc_id[r].startswith('P') else None

        for e in ents:                                   # points first
            if e['type'] == 'Point2D':
                pos = vec(e['props'].get('pos'))
                if pos:
                    sid = f'P{e["index"]}'
                    sc_id[e['index']] = sid
                    self.cmds.append({'command': 'sketch.point',
                                      'params': {'point': [mm(pos[0]), mm(pos[1])], 'id': sid, 'connect': False}})
        for e in ents:                                   # then curves
            t, ep = e['type'], e['props']
            # Inventor keeps the curve's mode in flags2 (InventorLoader's isConstructionMode):
            # 0x80000 / 0x04000000 construction, which never bounds a profile; 0x40 reference
            # (projected) geometry, which bounds one in Inventor: it stays a real curve when a
            # feature's profile uses it, and is construction otherwise (a projected axis
            # crossing a profile must not split it here)
            cons = self.is_construction(e)
            if t == 'Line2D':
                # points = [start, end, points lying on the line (midpoints...)]
                pts = [ref(x) for x in (ep.get('points') or [])[:2]]
                if len(pts) == 2 and all(pid(x) for x in pts) and pts[0] != pts[1]:
                    sid = f'L{e["index"]}'
                    self.cmds.append({'command': 'sketch.line', 'params': {
                        'points': [pid(pts[0]), pid(pts[1])], 'ids': [sid], 'connect': False,
                        'construction': cons}})
                    sc_id[e['index']] = sid
                else:
                    unsupported += 1
            elif t == 'Circle2D':
                c = ref(ep.get('center'))
                pts = [ref(x) for x in ep.get('points') or []]
                r = ep.get('r')
                if not pid(c) or r is None:
                    unsupported += 1
                    continue
                if len(pts) == 2 and all(pid(x) for x in pts) and pts[0] != pts[1]:
                    counters['a'] += 1
                    sid = f'a{counters["a"]}'
                    self.cmds.append({'command': 'sketch.arc.center_point', 'params': {
                        'center': pid(c), 'start': pid(pts[0]), 'end': pid(pts[1]), 'connect': False,
                        'construction': cons}})
                else:
                    counters['c'] += 1
                    sid = f'c{counters["c"]}'
                    self.cmds.append({'command': 'sketch.circle.center', 'params': {
                        'center': pid(c), 'radius': mm(r), 'connect': False, 'construction': cons}})
                sc_id[e['index']] = sid
            elif t == 'Ellipse2D':
                c = self.node(ref(ep.get('center')))
                pts = [ref(x) for x in ep.get('points') or []]
                da, a, b = vec(ep.get('dA')), ep.get('a'), ep.get('b')
                if c is None or da is None or a is None or b is None or (pts and all(pts) and pts[0] != pts[1]):
                    unsupported += 1          # elliptical arcs are not translated
                    continue
                cp = vec(c['props'].get('pos'))
                counters['e'] += 1
                sid = f'e{counters["e"]}'
                self.cmds.append({'command': 'sketch.ellipse', 'params': {
                    'center': [mm(cp[0]), mm(cp[1])],
                    'major': [mm(cp[0] + da[0] * a), mm(cp[1] + da[1] * a)],
                    'minor_radius': mm(b), 'connect': False}})
                counters['l'] += 2
                sc_id[e['index']] = sid
            elif t == 'BSplineCurve2D':
                # control point spline: poles (cm), degree (a2[2]), clamped knots (a3), weights (a4)
                poles = (ep.get('poles') or {}).get('values') or []
                a2 = ep.get('a2') or []
                deg = a2[2] if len(a2) > 2 and isinstance(a2[2], int) else None
                knots = (ep.get('a3') or {}).get('values') or []
                weights = (ep.get('a4') or {}).get('values') or []
                if cons:
                    continue                             # a construction spline bounds nothing
                if not poles or not deg or len(knots) != len(poles) + deg + 1 or (weights and deg != 2):
                    unsupported += 1
                    continue
                pts = [[mm(p[0]), mm(p[1])] for p in poles]
                ctrl = list(pts)
                # a clamped spline starts and ends on its end poles: join them to the sketch points there
                ends = [ref(x) for x in (ep.get('points') or [])[:2]]
                for k, pi in zip((0, -1), ends):
                    q = vec(self.node(pi)['props'].get('pos')) if pid(pi) else None
                    if q and math.hypot(mm(q[0]) - pts[k][0], mm(q[1]) - pts[k][1]) < 1e-3:
                        ctrl[k] = pid(pi)
                cmdp = {'points': ctrl, 'degree': deg, 'knots': knots}
                if weights:
                    cmdp['weights'] = weights
                self.cmds.append({'command': 'sketch.spline.control_knots', 'params': cmdp})
                counters['s'] = counters.get('s', 0) + 1
                sid = f's{counters["s"]}'
                sc_id[e['index']] = sid
                splines[sid] = (pts, deg, knots, weights)
            elif t in ('Spline2D', 'OffsetSpline2D', 'SplineHandle2D'):
                unsupported += 1
        for e in ents:                                   # associative ids for profiles
            ai = self.ai_of(e)
            if ai is not None and e['index'] in sc_id:
                ai_map[ai] = sc_id[e['index']]
        if unsupported:
            self.notes.append(f'sketch {name}: {unsupported} curve(s) not translated (splines / elliptical arcs)')
        # geometry as Inventor stored it (mm), used to keep only constraints/dimensions it satisfies
        geo = {}
        for e in ents:
            sid = sc_id.get(e['index'])
            if not sid:
                continue
            ep = e['props']
            if e['type'] == 'Point2D':
                pos = vec(ep.get('pos'))
                geo[sid] = ('P', (mm(pos[0]), mm(pos[1])))
            elif e['type'] == 'Line2D':
                a, b = [sc_id.get(ref(x)) for x in (ep.get('points') or [])[:2]]
                geo[sid] = ('L', a, b)
            elif e['type'] in ('Circle2D',):
                # arcs also keep their start / end point ids (an arc runs counter-clockwise)
                ends = [sc_id.get(ref(x)) for x in (ep.get('points') or [])[:2]]
                geo[sid] = ('C', sc_id.get(ref(ep.get('center'))), mm(ep.get('r')), *(ends if sid.startswith('a') else []))
            elif e['type'] == 'Ellipse2D':
                geo[sid] = ('E',)
            elif sid in splines:
                geo[sid] = ('S',) + splines[sid]
        self.geo = geo
        skipped = 0
        n_curves = sum(1 for v in geo.values() if v[0] != 'P')
        if n_curves > self.MAX_CONSTRAINED_CURVES:
            # imported artwork (logos, DXF): solving thousands of constraints takes SolidCraft
            # minutes; the geometry stays exactly as stored, without its constraints
            self.notes.append(f'sketch {name}: {n_curves} curves - constraints and dimensions left out '
                              f'(more than {self.MAX_CONSTRAINED_CURVES})')
            ents_c = []
        else:
            ents_c = ents
        for e in ents_c:
            cmd = self.constraint(e, sc_id)
            if cmd is None:
                continue
            if self.consistent(cmd):
                self.cmds.append(cmd)
            else:
                skipped += 1
        if skipped:
            self.notes.append(f'sketch {name}: {skipped} constraint(s)/dimension(s) left out (do not match the stored geometry)')
        self.cmds.append({'command': 'sketch.finish', 'params': {}})
        construction = {sc_id[e['index']] for e in ents if e['index'] in sc_id and e['type'] != 'Point2D'
                        and self.is_construction(e)}
        return {'name': name, 'ai': ai_map, 'normal': normal, 'sc_id': sc_id, 'geo': dict(geo),
                'origin': origin, 'x_dir': xd, 'y_dir': yd, 'construction': construction}

    # ---- geometric consistency: only keep what Inventor's stored geometry already satisfies
    def _pt(self, i):
        g = self.geo.get(i)
        return g[1] if g and g[0] == 'P' else None

    def _line(self, i):
        g = self.geo.get(i)
        if g and g[0] == 'L':
            a, b = self._pt(g[1]), self._pt(g[2])
            if a and b:
                return a, b
        return None

    def _circle(self, i):
        g = self.geo.get(i)
        if g and g[0] == 'C' and self._pt(g[1]):
            return self._pt(g[1]), g[2], g[1]
        return None

    def _value(self, v):
        if v is None:
            return None
        if v in getattr(self, 'values', {}):
            return self.values[v]
        q, _, _ = parse_quantity(v.replace(' ', '') if isinstance(v, str) else v)
        return q

    @staticmethod
    def angle_text_at(la, lb, value, tol=1e-3):
        """a text position inside the sector between lines la and lb whose angle is `value`
        (degrees), on its bisector; None when the stored lines make neither value nor 180-value."""
        (x1, y1), (x2, y2) = la
        (x3, y3), (x4, y4) = lb
        d1, d2 = (x2 - x1, y2 - y1), (x4 - x3, y4 - y3)
        den = d1[0] * d2[1] - d1[1] * d2[0]
        if abs(den) < 1e-12:
            return None                                   # parallel: no angle
        t = ((x3 - x1) * d2[1] - (y3 - y1) * d2[0]) / den
        X = (x1 + t * d1[0], y1 + t * d1[1])              # where the lines meet

        def ray(a, b):
            """unit vector from X towards the line's far end (its body lies that way)"""
            fa, fb = math.hypot(a[0] - X[0], a[1] - X[1]), math.hypot(b[0] - X[0], b[1] - X[1])
            q = a if fa >= fb else b
            L = math.hypot(q[0] - X[0], q[1] - X[1]) or 1.0
            return ((q[0] - X[0]) / L, (q[1] - X[1]) / L)
        u, w = ray(*la), ray(*lb)
        ang = math.degrees(math.acos(max(-1.0, min(1.0, u[0] * w[0] + u[1] * w[1]))))
        if abs(ang - value) < tol:
            s = (u[0] + w[0], u[1] + w[1])
        elif abs(180 - ang - value) < tol:
            s = (u[0] - w[0], u[1] - w[1])               # the sector next to it
        else:
            return None
        n = math.hypot(*s) or 1.0
        r = 0.4 * max(math.hypot(*d1), math.hypot(*d2), 1.0)
        return [round(X[0] + r * s[0] / n, 6), round(X[1] + r * s[1] / n, 6)]

    def consistent(self, cmd, tol=1e-3):
        c, p = cmd['command'], cmd['params']
        d2 = lambda a, b: math.hypot(a[0] - b[0], a[1] - b[1])

        def pl(pt, ln):          # point to infinite line
            (x1, y1), (x2, y2) = ln
            L = math.hypot(x2 - x1, y2 - y1)
            return abs((x2 - x1) * (y1 - pt[1]) - (x1 - pt[0]) * (y2 - y1)) / L if L > 1e-12 else d2(pt, ln[0])

        def direc(ln):
            (x1, y1), (x2, y2) = ln
            L = math.hypot(x2 - x1, y2 - y1) or 1.0
            return ((x2 - x1) / L, (y2 - y1) / L)
        if c == 'sketch.constraint.coincident':
            a, b = p['a'], p['b']
            pa, pb, la, lb, ca, cb = self._pt(a), self._pt(b), self._line(a), self._line(b), self._circle(a), self._circle(b)
            if pa and pb:
                return d2(pa, pb) < tol
            if pa and lb:
                return pl(pa, lb) < tol
            if pb and la:
                return pl(pb, la) < tol
            if pa and cb:
                return abs(d2(pa, cb[0]) - cb[1]) < tol
            if pb and ca:
                return abs(d2(pb, ca[0]) - ca[1]) < tol
            return False
        if c == 'sketch.constraint.horizontal_vertical':
            if 'line' in p:
                ln = self._line(p['line'])
                if not ln:
                    return False
                (x1, y1), (x2, y2) = ln
            else:
                a, b = (self._pt(x) for x in p['points'])
                if not a or not b:
                    return False
                (x1, y1), (x2, y2) = a, b
            return abs(y2 - y1) < tol if p.get('mode') == 'horizontal' else abs(x2 - x1) < tol
        if c in ('sketch.constraint.parallel', 'sketch.constraint.perpendicular', 'sketch.constraint.collinear'):
            la, lb = self._line(p['a']), self._line(p['b'])
            if not la or not lb:
                return False
            u, v = direc(la), direc(lb)
            cross, dot = abs(u[0] * v[1] - u[1] * v[0]), abs(u[0] * v[0] + u[1] * v[1])
            if c.endswith('perpendicular'):
                return dot < 1e-4
            if c.endswith('parallel'):
                return cross < 1e-4
            return cross < 1e-4 and pl(lb[0], la) < tol
        if c == 'sketch.constraint.tangent':
            la, lb, ca, cb = self._line(p['a']), self._line(p['b']), self._circle(p['a']), self._circle(p['b'])
            if la and cb:
                return abs(pl(cb[0], la) - cb[1]) < tol
            if lb and ca:
                return abs(pl(ca[0], lb) - ca[1]) < tol
            if ca and cb:
                dd = d2(ca[0], cb[0])
                return abs(dd - (ca[1] + cb[1])) < tol or abs(dd - abs(ca[1] - cb[1])) < tol
            return False
        if c == 'sketch.constraint.equal':
            la, lb, ca, cb = self._line(p['a']), self._line(p['b']), self._circle(p['a']), self._circle(p['b'])
            if la and lb:
                return abs(d2(*la) - d2(*lb)) < tol
            if ca and cb:
                return abs(ca[1] - cb[1]) < tol
            return False
        if c == 'sketch.constraint.symmetry':
            ln = self._line(p['line'])
            a, b = self._pt(p['a']), self._pt(p['b'])
            if not ln or not a or not b:
                return False
            mid = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
            u = direc(ln)
            ab = (b[0] - a[0], b[1] - a[1])
            return pl(mid, ln) < tol and abs(ab[0] * u[0] + ab[1] * u[1]) < tol
        if c == 'sketch.constraint.fix':
            return True
        if c == 'sketch.dimension':
            v = self._value(p.get('value'))
            ents, typ = p['entities'], p.get('type')
            if v is None:
                return False
            close = lambda x: abs(x - v) <= max(tol, 1e-6 * abs(v))
            if typ in ('radius', 'diameter'):
                cc = self._circle(ents[0])
                return bool(cc) and close(cc[1] if typ == 'radius' else 2 * cc[1])
            if typ == 'length':
                ln = self._line(ents[0])
                return bool(ln) and close(d2(*ln))
            if typ == 'angle':
                la, lb = self._line(ents[0]), self._line(ents[1])
                if not la or not lb:
                    return False
                at = self.angle_text_at(la, lb, v)
                if at is None:
                    return False
                # Inventor's own text position does not reliably pick the sector SolidCraft
                # reads from text_at; place it in the sector whose stored angle is the value
                p['text_at'] = at
                return True
            if typ in ('distance', 'horizontal', 'vertical'):
                # a circle in an Inventor distance means its centre
                ents = [self._circle(x)[2] if self._circle(x) else x for x in ents]
                p['entities'] = ents
                a, b = ents
                pa, pb, la, lb = self._pt(a), self._pt(b), self._line(a), self._line(b)
                if pa and pb:
                    options = {'distance': d2(pa, pb), 'horizontal': abs(pa[0] - pb[0]), 'vertical': abs(pa[1] - pb[1])}
                    order = [typ] + [k for k in options if k != typ]
                    for k in order:
                        if close(options[k]):
                            p['type'] = k
                            return True
                    return False
                if pa and lb:
                    return close(pl(pa, lb))
                if pb and la:
                    return close(pl(pb, la))
                if la and lb:
                    u, w = direc(la), direc(lb)
                    return abs(u[0] * w[1] - u[1] * w[0]) < 1e-4 and close(pl(lb[0], la))
                return False
        return True

    def constraint(self, e, sc_id):
        t, p = e['type'], e['props']
        g = lambda k: sc_id.get(ref(p.get(k)))
        if t == 'Geometric_Coincident2D':
            a, b = g('entity1'), g('entity2')
            if a and b and a != b:
                return {'command': 'sketch.constraint.coincident', 'params': {'a': a, 'b': b}}
        elif t in ('Geometric_Horizontal2D', 'Geometric_Vertical2D'):
            ln = g('line')
            if ln:
                return {'command': 'sketch.constraint.horizontal_vertical',
                        'params': {'line': ln, 'mode': 'horizontal' if 'Horizontal' in t else 'vertical'}}
        elif t in ('Geometric_AlignHorizontal2D', 'Geometric_AlignVertical2D'):
            a, b = g('entity1') or g('point1'), g('entity2') or g('point2')
            if a and b:
                return {'command': 'sketch.constraint.horizontal_vertical',
                        'params': {'points': [a, b], 'mode': 'horizontal' if 'Horizontal' in t else 'vertical'}}
        elif t in ('Geometric_Parallel2D', 'Geometric_Perpendicular2D', 'Geometric_Collinear2D'):
            a, b = g('line1') or g('entity1'), g('line2') or g('entity2')
            kind = {'Geometric_Parallel2D': 'parallel', 'Geometric_Perpendicular2D': 'perpendicular',
                    'Geometric_Collinear2D': 'collinear'}[t]
            if a and b:
                return {'command': f'sketch.constraint.{kind}', 'params': {'a': a, 'b': b}}
        elif t == 'Geometric_Tangential2D':
            a, b = g('entity1'), g('entity2')
            if a and b:
                return {'command': 'sketch.constraint.tangent', 'params': {'a': a, 'b': b}}
        elif t in ('Geometric_EqualLength2D', 'Geometric_EqualRadius2D'):
            a = g('line1') or g('circle1') or g('entity1')
            b = g('line2') or g('circle2') or g('entity2')
            if a and b:
                return {'command': 'sketch.constraint.equal', 'params': {'a': a, 'b': b}}
        elif t == 'Geometric_SymmetryLine2D':
            a, b, ln = g('entity1'), g('entity2'), g('symmetry')
            if a and b and ln:
                return {'command': 'sketch.constraint.symmetry', 'params': {'a': a, 'b': b, 'line': ln}}
        elif t == 'Geometric_Fix2D':
            x = g('entity') or g('entity1')
            if x:
                return {'command': 'sketch.constraint.fix', 'params': {'entity': x}}
        elif t.startswith('Dimension_'):
            val = self.param_expr(ref(p.get('parameter')))
            if not val:
                return None
            base = {'value': val, 'if_redundant': 'driven', 'scale_sketch': False}
            if t in ('Dimension_Diameter2D', 'Dimension_Radius2D'):
                c = g('circle')
                if c:
                    return {'command': 'sketch.dimension', 'params': dict(
                        base, entities=[c], type='diameter' if 'Diameter' in t else 'radius')}
            elif t in ('Dimension_Distance2D', 'Dimension_Distance_Horizontal2D', 'Dimension_Distance_Vertical2D'):
                a, b = g('entity1'), g('entity2')
                typ = 'horizontal' if 'Horizontal' in t else 'vertical' if 'Vertical' in t else 'distance'
                ents = [x for x in (a, b) if x]
                if len(ents) == 2:
                    return {'command': 'sketch.dimension', 'params': dict(base, entities=ents, type=typ)}
                if len(ents) == 1 and ents[0].startswith('L'):
                    return {'command': 'sketch.dimension', 'params': dict(base, entities=ents, type='length')}
            elif t == 'Dimension_Angle2Line2D':
                a, b = g('line1'), g('line2')
                if a and b:
                    # text_at (which picks the angle's sector) is set by consistent() from the geometry
                    return {'command': 'sketch.dimension', 'params': dict(base, entities=[a, b], type='angle')}
        return None

    # ...................................................................... features
    def features(self):
        return sorted([n for n in self.by_type('Feature')], key=lambda n: n['index'])

    def prop(self, f, i):
        lst = f['props'].get('properties') or []
        return self.node(ref(lst[i])) if i < len(lst) else None

    def profiles(self, patch, sk):
        if patch is None or sk is None:
            return None
        outer = self.node(ref(patch['props'].get('profile')))
        if outer is None:
            return None
        outers, holes = [], []
        for lp in outer['props'].get('parts') or []:
            loop = self.node(ref(lp))
            # loop flags: bit 8 = outer boundary, 16 = hole (24 = outer boundary that has holes)
            op = loop['props'].get('operation') if loop else None
            # flag 0: a loop the profile leaves out (seen on an inner circle of an extrusion
            # section whose area shows it is a hole): a hole as well
            if not isinstance(op, int) or (op and not (op & 24)):
                continue
            curves = []
            for er in loop['props'].get('edges') or []:
                se = self.node(ref(er))
                cid = sk['ai'].get(se['props'].get('entityAI')) if se else None
                if cid is None:
                    return None
                if cid not in curves:
                    curves.append(cid)
            if curves:
                (outers if op & 8 else holes).append(curves)
        if not outers:
            return None
        # one region per outer loop and no holes: name it by its curves (SolidCraft takes a loop's
        # islands as its holes). Otherwise Inventor's profile is a union of regions SolidCraft
        # sees separately (curves touching or crossing it): pick each of them by a point inside.
        drawn = {cid for cid, g in (sk.get('geo') or {}).items()
                 if g[0] in ('L', 'C', 'E', 'S') and cid not in (sk.get('construction') or set())}
        if not holes and drawn <= {c for o in outers for c in o}:
            return [{'curves': c} for c in outers]      # nothing else drawn: one region per loop
        scp = sk.get('sc_profiles')
        if scp:
            # every Inventor loop is exactly one of SolidCraft's regions (same curves, same holes)
            hole_sets = sorted(frozenset(h) for h in holes)
            exact = []
            for o in outers:
                m = [p for p in scp if set(p.get('curves') or []) == set(o)]
                if len(m) != 1:
                    break
                exact.append(m[0])
            if len(exact) == len(outers) and sorted(frozenset(h) for p in exact for h in p.get('holes') or []) == hole_sets:
                return [{'curves': c} for c in outers]
        if scp:
            picks = pick_sc_profiles(sk, outers, holes)
            if picks:
                return [{'point': q} for q in picks]
        groups = region_points(sk, outers, holes)
        if groups is not None:
            groups = merge_regions(groups, sk.get('sc_profiles'))
        if groups is not None and len(groups) != len(outers):
            return [{'point': g['point']} for g in groups]
        return [{'curves': c} for c in outers]

    def extrude(self, f, sketches):
        sk = sketches.get((f.get('participants') or [None])[0])
        op = (self.prop(f, 0) or {}).get('props', {}).get('value')
        opname = {1: 'new', 2: 'cut', 3: 'join', 4: 'intersect'}.get(op)
        if sk is None or opname is None:
            return None, 'no sketch / surface extrude'
        profs = self.profiles(self.prop(f, 1), sk)
        if not profs:
            return None, 'profile not resolved'
        dirn = vec((self.prop(f, 2) or {}).get('props', {}).get('dir'))
        # property 3: the extrusion goes against the stored direction (InventorLoader's 'Reversed')
        if dirn and (self.prop(f, 3) or {}).get('props', {}).get('value') is True:
            dirn = [-x for x in dirn]
        extent = (self.prop(f, 6) or {}).get('props', {}).get('value')
        midplane = (self.prop(f, 7) or {}).get('props', {}).get('value')
        prm = {'sketch': sk['name'], 'profiles': profs, 'operation': opname, 'name': f.get('name')}
        if 'point' in profs[0]:
            prm['exact_regions'] = True                  # each pick is exactly its region
        if extent == 5:
            prm['through_all'] = True
        elif extent == 4:
            # To Next: SolidCraft has no such extent; translate() finds the next face on the body
            # built so far and extrudes To Object there (which then follows that face)
            prm['_to_next'] = {'dir': dirn or sk['normal'], 'sketch': sk, 'profiles': profs}
        elif extent in (0, 1, 2, 12):
            d1 = self.param_expr(ref((f['props'].get('properties') or [None] * 5)[4]))
            if not d1:
                return None, 'no length'
            prm['distance'] = d1
            if extent == 12:
                # distance from a face or work plane (Inventor's "start from face")
                fr = self.target_point(f, (0x11, 0x08))
                if fr is None:
                    return None, 'extrude start face not resolved'
                prm['from'] = fr
        elif extent in (6, 7):
            # To (7) / From-To (6): a face (a point on it), a work plane or a point
            to = self.target_point(f, (0x12, 0x0B, 0x19))
            if to is None:
                return None, 'extrude To target not resolved'
            prm['to'] = to
            if extent == 6:
                fr = self.target_point(f, (0x11, 0x08))
                if fr is None:
                    return None, 'extrude From target not resolved'
                prm['from'] = fr
        else:
            return None, f'extent type {extent} not supported'
        taper = self.prop(f, 5)
        if taper is not None:
            tv, _, _ = parse_quantity(taper.get('value'))
            if tv:
                prm['taper'] = self.param_expr(taper['index'])
        if midplane:
            prm['direction'] = 'symmetric'
        else:
            if dirn and sum(a * b for a, b in zip(dirn, sk['normal'])) < 0:
                prm['direction'] = 'negative'
            lst = f['props'].get('properties') or []
            if len(lst) > 0x1B and lst[0x1B]:
                d2 = self.param_expr(ref(lst[0x1B]))
                if d2:
                    v2, _, _ = parse_quantity(self.node(ref(lst[0x1B])).get('value'))
                    if v2:
                        prm['distance2'] = d2
        return {'command': 'solid.extrude', 'params': prm}, None

    def fillet_spec(self, f):
        """constant-radius fillet -> (radius expression, edge count) or (None, why)."""
        if self.prop(f, 1) is not None:
            return None, 'variable-radius fillet'
        sets_node = self.prop(f, 0)
        if sets_node is None or sets_node.get('type') != 'FxFilletEdgeSetsConstantR':
            return None, 'fillet type not supported'
        radii, count = set(), 0
        for s in sets_node['props'].get('sets') or []:
            sn = self.node(ref(s))
            if not sn:
                continue
            radii.add(self.param_expr(ref(sn['props'].get('radius'))))
            ec = self.node(ref(sn['props'].get('edges')))
            count += len((ec or {}).get('props', {}).get('items') or [])
        radii.discard(None)
        if not radii:
            return None, 'fillet without radius'
        # several sets of different radii: translate() finds each radius's edges on its own
        return {'radius': sorted(radii)[0], 'radii': sorted(radii), 'count': count}, None

    def chamfer_spec(self, f):
        d1, d2 = self.prop(f, 2), self.prop(f, 3)
        typ = self.prop(f, 4)
        kind = None
        if typ is not None:
            vals, v = typ['props'].get('Values'), typ['props'].get('value')
            if isinstance(vals, list) and isinstance(v, int) and v < len(vals):
                kind = str(vals[v])
        if d1 is None:
            return None, 'chamfer without distance'
        spec = {'distance': self.param_expr(d1['index'])}
        if kind and 'Angle' in kind:
            ang = self.prop(f, 0x0A)
            if ang is None:
                return None, 'distance-angle chamfer without angle'
            spec['angle'] = self.param_expr(ang['index'])
        elif kind and 'Two' in kind and d2 is not None:
            spec['distance2'] = self.param_expr(d2['index'])
        flip = self.prop(f, 5)
        if flip is not None and flip['props'].get('value') is True:
            spec['flip'] = True
        return spec, None

    def mirror(self, f, bodies):
        """Mirror: plane (prop 0x0C) + mirrored features (prop 1) or whole bodies (prop 0x0A)."""
        plane = self.prop(f, 0x0C)
        if plane is None or not vec(plane['props'].get('normal')):
            return None, 'mirror plane not resolved'
        prm = {'plane': {'origin': [mm(x) for x in vec(plane['props'].get('center')) or [0, 0, 0]],
                         'normal': vec(plane['props'].get('normal'))}}
        feats = []
        flist = self.prop(f, 1)
        for r in (flist or {}).get('props', {}).get('lst0') or []:
            fn = self.node(ref(r))
            if fn and fn.get('name'):
                feats.append(fn['name'])
        if feats:
            prm['features'] = feats
        else:
            coll = self.prop(f, 0x0A) or self.prop(f, 0x09)
            items = [self.node(ref(r)) for r in (coll or {}).get('props', {}).get('items') or []]
            names = []
            for b in items:
                m = re.match(r'^Solid(\d+)$', (b or {}).get('name') or '')
                if m and f'Body{m.group(1)}' in bodies:
                    names.append(f'Body{m.group(1)}')
            if not names and items and bodies:
                # unnamed SurfaceBody nodes: the only body so far, or by creation order
                if len(bodies) == 1:
                    names = list(bodies)
                else:
                    order = sorted(n['index'] for n in self.by_type('SurfaceBody'))
                    for b in items:
                        k = order.index(b['index']) if b and b['index'] in order else -1
                        if 0 <= k < len(bodies):
                            names.append(bodies[k])
            if not names:
                return None, 'mirrored bodies not resolved'
            prm['bodies'] = names
            prm['combine'] = True
        return {'command': 'solid.mirror', 'params': prm}, None

    def target_point(self, f, slots):
        """a feature's face / work plane / point reference as a world point (mm): a face
        reference (151280F0) carries a point on the face, a work plane its centre."""
        for i in slots:
            n = self.prop(f, i)
            if not n:
                continue
            pr = n.get('props', {})
            p = vec(pr.get('pos')) if n.get('type') in ('151280F0', 'Point3D') else \
                vec(pr.get('center')) if n.get('type') == 'Plane' else None
            if p:
                return [mm(x) for x in p]
        return None

    HOLE_TYPES = {0: 'drilled', 1: 'countersink', 2: 'counterbore', 3: 'counterbore'}   # 3 = spot face

    def hole(self, f, sketches):
        """Hole on sketch points -> solid.hole {sketch, points}. Inventor's properties:
        0 HoleType, 1 diameter, 2 depth, 3 head cut diameter, 4 head cut depth, 5 head cut angle,
        6 drill point angle, 7 HoleCenterPoints, 9 ExtentType (1 distance, 5 all, 7 to),
        0x0D to-plane, 0x0E to-face, 0x10 direction."""
        typ = (self.prop(f, 0) or {}).get('props', {}).get('value')
        centers = self.prop(f, 7)
        if typ not in self.HOLE_TYPES:
            return None, f'hole type {typ} not supported'
        if centers is None:
            return None, 'hole placed without sketch points (linear / concentric placement)'
        pts = [ref(x) for x in centers['props'].get('points') or []]
        sk = next((s for s in sketches.values() if pts and all(f'P{p}' == s['sc_id'].get(p) for p in pts)), None)
        if sk is None:
            return None, 'hole centre points not found in one sketch'
        expr = lambda i: self.param_expr((self.prop(f, i) or {}).get('index'))
        val = lambda i: parse_quantity((self.prop(f, i) or {}).get('value'))[0]
        prm = {'sketch': sk['name'], 'points': [f'P{p}' for p in pts], 'diameter': expr(1), 'name': f.get('name')}
        if not prm['diameter']:
            return None, 'hole without diameter'
        kind = self.HOLE_TYPES[typ]
        extent = (self.prop(f, 9) or {}).get('props', {}).get('value')
        blind = extent != 5
        if kind == 'drilled':
            tip = val(6)
            prm['type'] = 'drilled' if blind and tip else 'simple'
            if blind and tip:
                prm['tip_angle'] = expr(6)
        elif kind == 'countersink':
            prm.update(type='countersink', cs_diameter=expr(3), cs_angle=expr(5))
        else:
            prm.update(type='counterbore', cb_diameter=expr(3), cb_depth=expr(4))
        # Inventor stores the hole's axis pointing out of the material (property 0x10); property
        # 0x11 reverses it. translate() turns the drilling direction into SolidCraft's flip.
        axis = vec((self.prop(f, 0x10) or {}).get('props', {}).get('dir')) or sk['normal']
        rev = (self.prop(f, 0x11) or {}).get('props', {}).get('value') is True
        prm['_dir'] = axis if rev else [-x for x in axis]
        if extent == 1:
            prm['depth'] = expr(2)
        elif extent == 7:
            plane = self.prop(f, 0x0D)
            if plane is not None and vec(plane['props'].get('normal')):
                prm['_to_plane'] = {'center': [mm(x) for x in vec(plane['props'].get('center'))],
                                    'normal': vec(plane['props'].get('normal'))}
            else:
                prm['_to_face'] = True           # depth measured on the exact solid
        elif extent != 5:
            return None, f'hole extent {extent} not supported'
        prm['_sketch'] = sk
        return {'command': 'solid.hole', 'params': prm}, None

    def revolve(self, f, sketches):
        sk = sketches.get((f.get('participants') or [None])[0])
        op = (self.prop(f, 0) or {}).get('props', {}).get('value')
        opname = {1: 'new', 2: 'cut', 3: 'join', 4: 'intersect'}.get(op)
        if sk is None or opname is None:
            return None, 'no sketch / surface revolve'
        profs = self.profiles(self.prop(f, 1), sk)
        axis = self.prop(f, 2)
        if not profs or axis is None:
            return None, 'profile/axis not resolved'
        pos, d = vec(axis['props'].get('pos')), vec(axis['props'].get('dir'))
        if not pos or not d:
            return None, 'axis has no position'
        prm = {'sketch': sk['name'], 'profiles': profs, 'operation': opname, 'name': f.get('name'),
               'axis': {'origin': [mm(x) for x in pos], 'dir': d}}
        if 'point' in profs[0]:
            prm['exact_regions'] = True
        extent = (self.prop(f, 3) or {}).get('props', {}).get('value')
        if extent == 1:
            a1 = self.prop(f, 4)
            direction = (self.prop(f, 5) or {}).get('props', {}).get('value')
            prm['angle'] = self.param_expr(a1['index']) if a1 else '360 deg'
            if direction == 1:
                prm['angle'] = f'-({prm["angle"]})'
            elif direction == 2:
                prm['direction'] = 'symmetric'
            lst = f['props'].get('properties') or []
            if len(lst) > 0x12 and lst[0x12]:
                prm['angle2'] = self.param_expr(ref(lst[0x12]))
        elif extent == 3:
            prm['angle'] = '360 deg'
        else:
            return None, f'revolve extent {extent} not supported'
        return {'command': 'solid.revolve', 'params': prm}, None


# ------------------------------------------------------------------------- SolidCraft I/O
def sc(*args, timeout=600):
    try:
        r = subprocess.run([SC_CLI, *args], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        # one slow model must not stop a whole batch: report it as that item's failure
        return 124, '', f'timeout: solidcraft-cli did not finish within {timeout} s'
    return r.returncode, r.stdout, r.stderr


def measure(path):
    with tempfile.TemporaryDirectory() as td:
        out = os.path.join(td, 'm.json')
        code, so, se = sc('eval', path, '--json-out', out, '--allow-errors')
        if not os.path.exists(out):
            return None
        with open(out, encoding='utf-8') as f:
            d = json.load(f)
    tot = d.get('total', {})
    names = [b.get('name') for b in d.get('bodies', [])]
    open_bodies = [b.get('name') for b in d.get('bodies', []) if b.get('closed') is False]
    boxes = [b.get('bbox') for b in d.get('bodies', []) if b.get('bbox')]
    if not boxes:
        return {'volume': tot.get('volume_mm3', 0), 'bbox': None, 'bodies': 0, 'names': names,
                'open': open_bodies, 'timeline': d.get('timeline', [])}
    lo = [min(b['min'][i] for b in boxes) for i in range(3)]
    hi = [max(b['max'][i] for b in boxes) for i in range(3)]
    return {'volume': tot.get('volume_mm3', 0), 'bbox': [lo, hi], 'bodies': len(boxes), 'names': names,
            'open': open_bodies, 'timeline': d.get('timeline', [])}


def repair_open(dest):
    """close imported bodies that came in as open shells: SolidCraft's body.repair sews free edges
    (gaps up to 0.2 mm) into a solid. One eval, and one run only when something is open."""
    m = measure(dest)
    if not m or not m.get('open'):
        return {'open_before': 0, 'open_after': 0}
    before = len(m['open'])
    # pass 1: sew free edges that pair up (gaps up to 0.2 mm);
    # pass 2: what is still open has faces missing (the ACIS->STEP export dropped them):
    #         sew with a wider gap and patch the holes so the part becomes a real solid
    for params in ({}, {'gap': '1 mm', 'patch_holes': True}):
        with tempfile.TemporaryDirectory() as td:
            sp = os.path.join(td, 'repair.json')
            with open(sp, 'w', encoding='utf-8') as f:
                json.dump({'commands': [{'command': 'body.repair', 'params': dict(params, body=n)}
                                        for n in m['open']]}, f)
            sc('run', sp, '--in', dest, '--save', dest, '--allow-errors', '--quiet')
        m = measure(dest)
        if not m or not m.get('open'):
            break
    return {'open_before': before, 'open_after': len((m or {}).get('open', [])), 'patched': True}


def query(design, cmds):
    """run read-only commands against a saved design; returns their results."""
    with tempfile.TemporaryDirectory() as td:
        sp, res = os.path.join(td, 'q.json'), os.path.join(td, 'r.json')
        with open(sp, 'w', encoding='utf-8') as f:
            json.dump({'commands': cmds}, f)
        sc('run', sp, '--in', design, '--allow-errors', '--results', '--json-out', res, '--quiet')
        if not os.path.exists(res):
            return []
        with open(res, encoding='utf-8') as f:
            try:
                out = json.load(f)
            except Exception:
                return []
    return out if isinstance(out, list) else []


def curve_segments(geo, cid, n=48):
    """a sketch curve (from Part.sketch's geo) as straight segments in sketch mm: lines as they
    are, arcs counter-clockwise from start to end and circles whole, n pieces each.
    None when the curve's geometry is not known (ellipses, splines)."""
    g = geo.get(cid)
    pt = lambda i: geo[i][1] if i in geo and geo[i][0] == 'P' else None
    if not g:
        return None
    if g[0] == 'L':
        a, b = pt(g[1]), pt(g[2])
        return [(a, b)] if a and b else None
    if g[0] == 'C':
        c, r = pt(g[1]), g[2]
        if not c or r is None:
            return None
        if len(g) >= 5 and pt(g[3]) and pt(g[4]):
            s, e = pt(g[3]), pt(g[4])
            a0, a1 = math.atan2(s[1] - c[1], s[0] - c[0]), math.atan2(e[1] - c[1], e[0] - c[0])
            if a1 <= a0:
                a1 += 2 * math.pi
        else:
            a0, a1 = 0.0, 2 * math.pi
        arc = [(c[0] + r * math.cos(a0 + (a1 - a0) * k / n), c[1] + r * math.sin(a0 + (a1 - a0) * k / n))
               for k in range(n + 1)]
        return list(zip(arc, arc[1:]))
    if g[0] == 'S':
        poles, deg, knots, weights = g[1], g[2], g[3], g[4]
        ws = weights or [1.0] * len(poles)
        lo, hi = knots[deg], knots[-deg - 1]

        def at(u):                                       # de Boor (rational when weighted)
            k = max(deg, min(len(poles) - 1, next((i for i in range(deg, len(knots) - deg - 1)
                                                    if knots[i] <= u < knots[i + 1]), len(poles) - 1)))
            d = [[poles[j][0] * ws[j], poles[j][1] * ws[j], ws[j]] for j in range(k - deg, k + 1)]
            for r in range(1, deg + 1):
                for j in range(deg, r - 1, -1):
                    den = knots[j + 1 + k - r] - knots[j + k - deg]
                    a = (u - knots[j + k - deg]) / den if den else 0.0
                    d[j] = [(1 - a) * d[j - 1][m] + a * d[j][m] for m in range(3)]
            return (d[deg][0] / d[deg][2], d[deg][1] / d[deg][2])
        pts = [at(lo + (hi - lo) * k / (2 * n)) for k in range(2 * n)] + [tuple(poles[-1])]
        return list(zip(pts, pts[1:]))
    return None


def _inside(segs, q):
    """even-odd point-in-loop test against a loop's segments"""
    cross = False
    for (x1, y1), (x2, y2) in segs:
        if (y1 > q[1]) != (y2 > q[1]) and q[0] < x1 + (q[1] - y1) * (x2 - x1) / (y2 - y1):
            cross = not cross
    return cross


def _cross(p, q, a, b):
    """do segments pq and ab cross (touching counts)?"""
    o = lambda u, v, w: (v[0] - u[0]) * (w[1] - u[1]) - (v[1] - u[1]) * (w[0] - u[0])
    d1, d2, d3, d4 = o(a, b, p), o(a, b, q), o(p, q, a), o(p, q, b)
    return (d1 * d2 <= 0) and (d3 * d4 <= 0) and not (d1 == d2 == 0)


def region_points(sk, outers, holes, grid=140):
    """Inventor's profile (outer loops minus hole loops, as lists of curve ids) as the regions
    SolidCraft will see, which every drawn curve of the sketch bounds: a grid over the profile is
    split where a drawn curve passes between neighbours, and each connected group gives one
    point, the one deepest inside it. None when a curve's geometry is unknown."""
    geo = sk.get('geo') or {}
    cons = sk.get('construction') or set()
    loop_segs = []
    for ids in outers + holes:
        segs = []
        for cid in ids:
            s = curve_segments(geo, cid)
            if s is None:
                return None
            segs += s
        loop_segs.append(segs)
    out_segs, hole_segs = loop_segs[:len(outers)], loop_segs[len(outers):]
    drawn = []                                           # (segment, curve id)
    for cid, g in geo.items():
        if g[0] in ('L', 'C', 'S') and cid not in cons:
            s = curve_segments(geo, cid)
            if s:
                drawn += [(seg, cid) for seg in s]
    xs = [p[0] for s in out_segs for seg in s for p in seg]
    ys = [p[1] for s in out_segs for seg in s for p in seg]
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    span = max(x1 - x0, y1 - y0) or 1.0
    step = span / grid
    nx, ny = int((x1 - x0) / step) + 2, int((y1 - y0) / step) + 2
    # bucket the drawn segments by grid cell so each neighbour test looks at a few of them
    buckets = {}
    for seg, cid in drawn:
        (ax, ay), (bx, by) = seg
        for i in range(int((min(ax, bx) - x0) / step) - 1, int((max(ax, bx) - x0) / step) + 2):
            for j in range(int((min(ay, by) - y0) / step) - 1, int((max(ay, by) - y0) / step) + 2):
                buckets.setdefault((i, j), []).append((seg, cid))
    P = lambda i, j: (x0 + (i + 0.5) * step, y0 + (j + 0.5) * step)
    members = {}
    for i in range(nx):
        for j in range(ny):
            q = P(i, j)
            if any(_inside(s, q) for s in out_segs) and not any(_inside(s, q) for s in hole_segs):
                members[(i, j)] = True
    parent = {k: k for k in members}

    def find(k):
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k
    cut, bounds = set(), {}                              # bounds: member -> curves met next to it
    for (i, j) in members:
        for di, dj in ((1, 0), (0, 1), (-1, 0), (0, -1)):
            nb = (i + di, j + dj)
            p, q = P(i, j), P(*nb)
            hit = {cid for seg, cid in buckets.get((i, j), ()) if _cross(p, q, *seg)}
            if hit:
                bounds.setdefault((i, j), set()).update(hit)
                cut.add((i, j))
            elif nb in members and (di, dj) in ((1, 0), (0, 1)):
                parent[find((i, j))] = find(nb)
    groups = {}
    for k in members:
        groups.setdefault(find(k), []).append(k)
    out = []
    for g in groups.values():
        gs = set(g)
        # depth: steps to the group's edge (a neighbour outside it or across a curve)
        edge = [k for k in g if k in cut or any((k[0] + a, k[1] + b) not in gs for a, b in ((1, 0), (-1, 0), (0, 1), (0, -1)))]
        depth = {k: 0 for k in edge}
        frontier = list(edge)
        while frontier:
            nxt = []
            for (i, j) in frontier:
                for a, b in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    k = (i + a, j + b)
                    if k in gs and k not in depth:
                        depth[k] = depth[(i, j)] + 1
                        nxt.append(k)
            frontier = nxt
        best = max(g, key=lambda k: (depth.get(k, 0), -abs(k[0] - nx / 2) - abs(k[1] - ny / 2)))
        cx = sum(P(*k)[0] for k in g) / len(g)
        cy = sum(P(*k)[1] for k in g) / len(g)
        out.append({'point': [round(c, 6) for c in P(*best)], 'curves': set().union(*[bounds.get(k, set()) for k in g]),
                    'centroid': (cx, cy), 'area': len(g) * step * step})
    out.sort(key=lambda r: -r['area'])
    return out


def pick_sc_profiles(sk, outers, holes, grid=160):
    """Inventor's profile (outer loops minus holes) as point picks on SolidCraft's own regions
    (sketch.inspect): the whole sketch is split into grid regions by its drawn curves (groups
    touching the border are outside every loop), each SolidCraft region is matched to the grid
    region with the nearest centroid and a similar area, and is taken when that region's deepest
    point lies in Inventor's profile. None when this cannot be worked out."""
    scp = sk.get('sc_profiles')
    geo = sk.get('geo') or {}
    if not scp:
        return None
    loops = []
    for ids in outers + holes:
        segs = []
        for cid in ids:
            s = curve_segments(geo, cid)
            if s is None:
                return None
            segs += s
        loops.append(segs)
    out_segs, hole_segs = loops[:len(outers)], loops[len(outers):]
    cons = sk.get('construction') or set()
    drawn = []
    for cid, g in geo.items():
        if g[0] in ('L', 'C', 'S') and cid not in cons:
            s = curve_segments(geo, cid)
            if s:
                drawn += s
    if not drawn:
        return None
    xs = [p[0] for seg in drawn for p in seg]
    ys = [p[1] for seg in drawn for p in seg]
    span = max(max(xs) - min(xs), max(ys) - min(ys)) or 1.0
    step = span / grid
    x0, y0 = min(xs) - 2 * step, min(ys) - 2 * step
    nx, ny = int((max(xs) - x0) / step) + 3, int((max(ys) - y0) / step) + 3
    buckets = {}
    for seg in drawn:
        (ax, ay), (bx, by) = seg
        for i in range(int((min(ax, bx) - x0) / step) - 1, int((max(ax, bx) - x0) / step) + 2):
            for j in range(int((min(ay, by) - y0) / step) - 1, int((max(ay, by) - y0) / step) + 2):
                buckets.setdefault((i, j), []).append(seg)
    P = lambda i, j: (x0 + (i + 0.5) * step, y0 + (j + 0.5) * step)
    parent = {(i, j): (i, j) for i in range(nx) for j in range(ny)}

    def find(k):
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k
    cut = set()
    for i in range(nx):
        for j in range(ny):
            for di, dj in ((1, 0), (0, 1)):
                nb = (i + di, j + dj)
                if nb not in parent:
                    continue
                if any(_cross(P(i, j), P(*nb), *seg) for seg in buckets.get((i, j), ())):
                    cut.add((i, j))
                    cut.add(nb)
                else:
                    parent[find((i, j))] = find(nb)
    groups = {}
    for k in parent:
        groups.setdefault(find(k), []).append(k)
    border = lambda k: k[0] in (0, nx - 1) or k[1] in (0, ny - 1)
    regions = []
    for g in groups.values():
        if any(border(k) for k in g):
            continue                                     # outside every closed loop
        gs = set(g)
        edge = [k for k in g if k in cut or any((k[0] + a, k[1] + b) not in gs for a, b in ((1, 0), (-1, 0), (0, 1), (0, -1)))]
        depth = {k: 0 for k in edge}
        frontier = list(edge)
        while frontier:
            nxt = []
            for (i, j) in frontier:
                for a, b in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    k = (i + a, j + b)
                    if k in gs and k not in depth:
                        depth[k] = depth[(i, j)] + 1
                        nxt.append(k)
            frontier = nxt
        best = max(g, key=lambda k: depth.get(k, 0))
        regions.append({'point': P(*best), 'area': len(g) * step * step,
                        'centroid': (sum(P(*k)[0] for k in g) / len(g), sum(P(*k)[1] for k in g) / len(g))})
    if not regions:
        return None
    picks = []
    for p in scp:
        c, a = p.get('centroid_sketch'), p.get('area_mm2') or 0.0
        if not c:
            return None
        r = min(regions, key=lambda r: math.dist(r['centroid'], c) / span + abs(r['area'] - a) / max(a, step * step))
        q = r['point']
        if any(_inside(s, q) for s in out_segs) and not any(_inside(s, q) for s in hole_segs):
            if [round(x, 6) for x in q] not in picks:
                picks.append([round(x, 6) for x in q])
    return picks or None


def merge_regions(groups, sc_profiles):
    """grid groups -> one per SolidCraft profile (sketch.inspect's): a group belongs to the profile
    whose boundary curves include all the curves the group met, nearest by centroid; a profile
    reached by several groups (a region the grid split at a narrow neck) keeps the largest."""
    if not sc_profiles:
        return groups
    chosen = {}
    for g in groups:
        bound = lambda p: set(p.get('curves') or []).union(*[set(h) for h in p.get('holes') or []])
        best = max((len(g['curves'] & bound(p)) for p in sc_profiles), default=0)
        cands = [p for p in sc_profiles if best and len(g['curves'] & bound(p)) == best]
        if not cands:
            return groups                                # cannot tell: keep every group
        c = min(cands, key=lambda p: math.dist(g['centroid'], p.get('centroid_sketch') or (0, 0)))
        if c['index'] not in chosen or chosen[c['index']]['area'] < g['area']:
            chosen[c['index']] = g
    return list(chosen.values())


def profile_interior(sk, profiles):
    """a point (sketch mm) inside the first profile (its pick point, or a point inside its loop)"""
    if not profiles:
        return None
    if 'point' in profiles[0]:
        return tuple(profiles[0]['point'])
    pts = region_points(sk, [profiles[0].get('curves') or []], [])
    return tuple(pts[0]['point']) if pts else None


def sketch_to_world(sk, q):
    o, xd, yd = sk['origin'], sk['x_dir'], sk['y_dir']
    return [o[i] + q[0] * xd[i] + q[1] * yd[i] for i in range(3)]


def classify_world(design, bodies, points):
    """'in' / 'out' / 'on' for each point against the union of the bodies"""
    chunks = [points[i:i + 256] for i in range(0, len(points), 256)]
    res = query(design, [{'command': 'inspect.classify_points', 'params': {'body': b, 'points': ch}}
                         for ch in chunks for b in bodies])
    state = ['out'] * len(points)
    for ci in range(len(chunks)):
        for bi in range(len(bodies)):
            r = res[ci * len(bodies) + bi] if ci * len(bodies) + bi < len(res) else None
            for k, c in enumerate((r or {}).get('results', []) if isinstance(r, dict) else []):
                cl = {'inside': 'in', 'outside': 'out'}.get(c.get('class'), c.get('class')) if isinstance(c, dict) else None
                if cl == 'in' or (cl == 'on' and state[ci * 256 + k] == 'out'):
                    state[ci * 256 + k] = cl
    return state


def to_next_point(design, bodies, sk, profiles, direction, reach=2000.0):
    """To Next: the first point where a ray from inside the profile, along the extrusion
    direction, goes from material to air or air to material on the body built so far."""
    q = profile_interior(sk, profiles)
    if q is None or not bodies:
        return None
    return ray_crossing(design, bodies, sketch_to_world(sk, q), direction, reach)


def ray_crossing(design, bodies, P, direction, reach=2000.0):
    """the first point along the ray from P where it passes between material and air"""
    n = math.sqrt(sum(x * x for x in direction)) or 1.0
    D = [x / n for x in direction]
    at = lambda t: [P[i] + t * D[i] for i in range(3)]

    def classify(ts):
        return classify_world(design, bodies, [at(t) for t in ts])
    ts = [1e-3] + [reach * (k / 400) ** 2 for k in range(1, 401)]     # fine near the sketch, coarse far away
    st = classify(ts)
    first = next((s for s in st if s != 'on'), None)
    k = next((k for k in range(1, len(st)) if st[k] not in ('on', first)), None)
    if first is None or k is None:
        return None
    lo, hi = ts[k - 1], ts[k]
    for _ in range(4):                                   # narrow the crossing down (to ~1e-6 of reach)
        sub = [lo + (hi - lo) * j / 16 for j in range(17)]
        s2 = classify(sub)
        j = next((j for j in range(1, 17) if s2[j] not in ('on', first)), 16)
        lo, hi = sub[j - 1], sub[j]
    return [round(x, 6) for x in at((lo + hi) / 2)]


class EdgeFinder:
    """Finds the edges a fillet/chamfer acted on: edges of the native body built so far whose
    midpoint is no longer on the surface of the exact final solid."""

    def __init__(self, step, workdir):
        self.exact = os.path.join(workdir, 'exact.sc')
        ok, _ = run_script([{'command': 'file.insert_step', 'params': {'path': step, 'flatten': True}}], self.exact)
        m = measure(self.exact) if ok else None
        self.bodies = [n for n in (m or {}).get('names', []) if n]

    def changed_edges(self, design, body_names, size=None, kind='fillet', ring=24):
        """edges whose midpoint left the final surface. With `size` (the fillet radius or chamfer
        distance, mm) each candidate is also probed on a ring of points around it, 3 x size out,
        in the plane across the edge: a fillet or chamfer leaves that ring as it was (the faces
        further out are untouched), a later feature that cut the edge away changes it too, and
        a ring half in material is a smooth (tangent) edge, which nothing rounds."""
        edges, axes = [], {}
        res = query(design, [{'command': 'model.edges', 'params': {'body': b}} for b in body_names] +
                    ([{'command': 'model.faces', 'params': {'body': b}} for b in body_names] if size else []))
        for r in res:
            if isinstance(r, dict):
                for f in r.get('faces', []) or []:
                    ax = f.get('plane_normal') or (f.get('cylinder') or {}).get('axis') or (f.get('cone') or {}).get('axis')
                    if ax:
                        axes[(r.get('body'), f.get('name'))] = ax
        for r in res:
            if isinstance(r, dict):
                for e in r.get('edges', []) or []:
                    if not e.get('mid') or (size and '|' not in (e.get('name') or '|')):
                        continue                         # no point / a seam (an edge of one face)
                    s, en, m = e.get('start'), e.get('end'), e['mid']
                    if s and en and math.dist(s, en) < 1e-6 and math.dist(s, m) > 1e-6:
                        # a closed circle: start and mid are opposite; its axis is an adjacent
                        # plane's normal or cylinder's axis, and the chord to orient the ring by
                        # is its tangent at mid
                        ax = next((axes[(r.get('body'), fn)] for fn in (e.get('name') or '').split('|')
                                   if (r.get('body'), fn) in axes), None)
                        if ax:
                            c = [(s[i] + m[i]) / 2 for i in range(3)]
                            rv = [m[i] - c[i] for i in range(3)]
                            tg = [ax[1] * rv[2] - ax[2] * rv[1], ax[2] * rv[0] - ax[0] * rv[2], ax[0] * rv[1] - ax[1] * rv[0]]
                            s = [m[i] - tg[i] for i in range(3)]
                            en = [m[i] + tg[i] for i in range(3)]
                    edges.append((r.get('body'), m, s, en))
        if not edges or not self.bodies:
            return []
        st = classify_world(self.exact, self.bodies, [e[1] for e in edges])
        cand = [e for e, s in zip(edges, st) if s != 'on']
        if not size or not cand:
            return [(b, m) for b, m, _, _ in cand]
        rho = 3.0 * size
        probes, owners, small, small_owner = [], [], [], []
        for k, (b, m, s, e) in enumerate(cand):
            if not s or not e:
                continue
            t = [e[i] - s[i] for i in range(3)]
            n = math.sqrt(sum(x * x for x in t))
            if n < 1e-6:
                continue                                 # a closed edge: no chord to orient the ring
            t = [x / n for x in t]
            a = [1.0, 0.0, 0.0] if abs(t[0]) < 0.9 else [0.0, 1.0, 0.0]
            u = [t[1] * a[2] - t[2] * a[1], t[2] * a[0] - t[0] * a[2], t[0] * a[1] - t[1] * a[0]]
            nu = math.sqrt(sum(x * x for x in u))
            u = [x / nu for x in u]
            v = [t[1] * u[2] - t[2] * u[1], t[2] * u[0] - t[0] * u[2], t[0] * u[1] - t[1] * u[0]]
            for j in range(ring):
                th = 2 * math.pi * (j + 0.5) / ring
                probes.append([m[i] + rho * (math.cos(th) * u[i] + math.sin(th) * v[i]) for i in range(3)])
                owners.append(k)
            # a small ring on the body as it is now gives the wedge (its angle and bisector)
            # without reaching past thin walls
            for j in range(ring):
                th = 2 * math.pi * (j + 0.5) / ring
                small.append([m[i] + 0.15 * size * (math.cos(th) * u[i] + math.sin(th) * v[i]) for i in range(3)])
                small_owner.append(k)
        if not probes:
            return [(b, m) for b, m, _, _ in cand]
        now = classify_world(design, body_names, probes + small)
        now, now_small = now[:len(probes)], now[len(probes):]
        fin = classify_world(self.exact, self.bodies, probes)
        keep = set(range(len(cand)))
        stats = {}
        for k, a, f in zip(owners, now, fin):
            s = stats.setdefault(k, {'tot': 0, 'agree': 0, 'in': [], 'all': []})
            s['tot'] += 1
            s['agree'] += a == f
        for idx, (k, a) in enumerate(zip(small_owner, now_small)):
            s = stats.setdefault(k, {'tot': 0, 'agree': 0, 'in': [], 'all': []})
            s['all'].append(small[idx])
            if a == 'in':
                s['in'].append(small[idx])
        # the corner test along the bisector of the material wedge (or of the air wedge, for a
        # concave edge, where a fillet adds material): air just before where this feature's
        # surface would be, material just after it
        checks = []
        for k, s in stats.items():
            tot, n_small = s['tot'], len(s['all'])
            frac = len(s['in']) / n_small if n_small else 0.0
            if s['agree'] < 0.8 * tot or abs(frac - 0.5) < 0.07 or not s['in'] or len(s['in']) == n_small:
                keep.discard(k)
                continue
            m = cand[k][1]
            convex = frac < 0.5
            side = s['in'] if convex else [p for p in s['all'] if p not in s['in']]
            b = [sum(p[i] - m[i] for p in side) for i in range(3)]
            nb = math.sqrt(sum(x * x for x in b)) or 1.0
            b = [x / nb for x in b]
            alpha = 2 * math.pi * (frac if convex else 1 - frac)          # the wedge's angle
            half = max(alpha / 2, 1e-3)
            D = size * (1 / math.sin(half) - 1) if kind == 'fillet' else size * math.cos(half)
            if D <= 1e-6:
                continue
            checks.append((k, convex, [m[i] + 0.6 * D * b[i] for i in range(3)], [m[i] + 1.6 * D * b[i] for i in range(3)]))
        if checks:
            cl = classify_world(self.exact, self.bodies, [p for c in checks for p in c[2:]])
            for j, (k, convex, _, _) in enumerate(checks):
                near, far = cl[2 * j], cl[2 * j + 1]
                removed, kept = ('out', 'in') if convex else ('in', 'out')
                if near != removed or far != kept:
                    keep.discard(k)
        return [(cand[k][0], cand[k][1]) for k in sorted(keep)]


def same(a, b, vol_tol=2e-3, box_tol=0.05):
    if not a or not b or not a['bbox'] or not b['bbox']:
        return False
    if abs(a['volume'] - b['volume']) > vol_tol * max(1.0, abs(b['volume'])):
        return False
    return all(abs(a['bbox'][k][i] - b['bbox'][k][i]) <= box_tol for k in range(2) for i in range(3))


def run_script(cmds, dest, keep=None, base=None):
    """run cmds and save dest; with base (a saved design) they run on top of it, which spares
    rebuilding its parameters and sketches (seconds for a sketch with thousands of curves)."""
    if base and not cmds:
        shutil.copyfile(base, dest)
        return True, []
    script = {'about': {'generator': 'sc_translate.py (Inventor via InventorLoader)'}, 'commands': cmds}
    with tempfile.TemporaryDirectory() as td:
        sp = os.path.join(td, 'script.json')
        with open(sp, 'w', encoding='utf-8') as f:
            json.dump(script, f, indent=1)
        if keep:
            with open(keep, 'w', encoding='utf-8') as f:
                json.dump(script, f, indent=1)
        res = os.path.join(td, 'res.json')
        code, so, se = sc('run', sp, *(['--in', base] if base else []), '--save', dest, '--allow-errors',
                          '--results', '--json-out', res, '--quiet')
        results = []
        if os.path.exists(res):
            with open(res, encoding='utf-8') as f:
                try:
                    results = json.load(f)
                except Exception:
                    results = []
    errors = []
    if isinstance(results, list):
        for c, r in zip(cmds, results):
            if isinstance(r, dict) and (r.get('error') or r.get('refused')):
                errors.append(f"{c['command']}: {str(r.get('error') or r.get('refused'))[:160]}")
    if code != 0 and not errors:
        errors.append((se or so).strip()[-400:])
    return os.path.exists(dest), errors


DROPPABLE = ('sketch.dimension', 'sketch.constraint.', 'sketch.point', 'sketch.line', 'sketch.circle',
             'sketch.arc', 'sketch.ellipse', 'parameters.add')
STEP_ERR = re.compile(r'step (\d+) \(([\w.]+)\)')


def run_script_robust(cmds, dest, keep=None, max_retries=80, literals=None):
    """run_script, but a sketch constraint / dimension / entity SolidCraft refuses (for example
    one that would over-constrain the sketch) is dropped and the build re-run; anything else
    (a feature) still fails. Returns ok, errors, dropped[(command, reason)]."""
    cmds = list(cmds)
    dropped = []
    for _ in range(max_retries):
        if os.path.exists(dest):
            os.remove(dest)
        ok, errors = run_script(cmds, dest, keep)
        if ok and not errors:
            return ok, errors, dropped, cmds
        m = STEP_ERR.search(' '.join(errors))
        if not m:
            return ok, errors, dropped, cmds
        n, name = int(m.group(1)), m.group(2)
        # SolidCraft numbers steps from 1
        idx = n - 1 if 0 <= n - 1 < len(cmds) and cmds[n - 1]['command'] == name else None
        if idx is None or not cmds[idx]['command'].startswith(DROPPABLE):
            return ok, errors, dropped, cmds
        reason = ' '.join(errors)[:200]
        # a parameter expression SolidCraft's unit checking refuses (Inventor is lenient about
        # mixing units): keep the parameter with its exact value instead of dropping it
        if cmds[idx]['command'] == 'parameters.add' and literals:
            prm = cmds[idx]['params']
            lit = literals.get(prm.get('name'))
            if lit and prm.get('expression') != lit:
                dropped.append(('parameters.add', f"{prm['name']}: expression \"{prm['expression']}\" -> value {lit}", reason))
                cmds[idx] = {'command': 'parameters.add', 'params': dict(prm, expression=lit)}
                continue
        dropped.append((cmds[idx]['command'], json.dumps(cmds[idx]['params'])[:120], reason))
        del cmds[idx]
    return os.path.exists(dest), ['too many refused sketch commands'], dropped, cmds


FREECADCMD = freecadcmd()


def solidify(step, dest):
    """sew a surfaces-only STEP into solids with FreeCAD (fc_solidify.py), else mesh it."""
    out_step, out_stl = dest + '.sewn.step', dest + '.surfaces.stl'
    env = dict(os.environ, FC_IN=step, FC_OUT_STEP=out_step, FC_OUT_STL=out_stl)
    try:
        subprocess.run([FREECADCMD, os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fc_solidify.py')],
                       env=env, timeout=900, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return {'route': None, 'error': 'timeout'}
    except OSError:
        return {'route': None, 'error': 'FreeCAD not installed (needed only to sew a surfaces-only solid)'}
    try:
        with open(out_step + '.json') as f:
            r = json.load(f)
    except Exception:
        return {'route': None, 'error': 'no result'}
    r['step'], r['stl'] = out_step, out_stl
    return r


# --------------------------------------------------------------------------------- main
FALLBACKS = ('solid', 'partial')


def translate(out_dir, dest, name=None, keep_dir=None, stl_hint=None, fallback='solid'):
    with tempfile.TemporaryDirectory() as work:
        return _translate(out_dir, dest, name, keep_dir, stl_hint, fallback, work)


def _translate(out_dir, dest, name, keep_dir, stl_hint, fallback, work):
    """fallback - what a part gets when its feature tree cannot be rebuilt completely:
         'solid'   the exact solid + every parameter and sketch (the shape is always right)
         'partial' the native tree up to the first feature that cannot be rebuilt, which the
                   report names together with the features after it (stays fully editable)"""
    if fallback not in FALLBACKS:
        raise ValueError(f'fallback must be one of {FALLBACKS}')
    part = Part(out_dir)
    rep = {'part': name or os.path.basename(dest), 'notes': part.notes, 'fallback': fallback}
    n_params = part.parameters()
    param_cmds = list(part.cmds)

    sketches, sk_cmds = {}, []
    for sk in sorted(part.by_type('Sketch2D'), key=lambda n: n['index']):
        before = len(part.cmds)
        r = part.sketch(sk)
        if r:
            sketches[sk['index']] = r
    sk_cmds = part.cmds[len(param_cmds):]

    feats = part.features()
    kinds = [f.get('subtype') or '?' for f in feats]
    solid_feats = [f for f in feats if f.get('subtype') not in IGNORED_FEATURES]
    unsupported = sorted({k for k in kinds if k not in NATIVE_FEATURES | IGNORED_FEATURES})
    if any(k in IGNORED_FEATURES for k in kinds) and solid_feats:
        unsupported = sorted(set(unsupported) | {'Reference body'})
    rep.update({'parameters': n_params, 'sketches': len(sketches),
                'features': [f'{f.get("name")} ({f.get("subtype")})' for f in feats]})
    keep = (lambda tag: os.path.join(keep_dir, f'{os.path.basename(dest)}.{tag}.script.json')) if keep_dir else (lambda tag: None)
    has_faces = os.path.exists(part.step) and 'ADVANCED_FACE' in open(part.step, encoding='latin-1').read()
    literals = getattr(part, 'literals', None)
    base_sc = None                          # the saved parameters + sketches, once built

    def run_fx(fx, dest_path, keep_path=None):
        """build parameters + sketches + fx: on top of the saved base when there is one"""
        if keep_path:
            with open(keep_path, 'w', encoding='utf-8') as fh:
                json.dump({'commands': param_cmds + sk_cmds + fx}, fh, indent=1)
        if base_sc:
            return run_script(fx, dest_path, base=base_sc)
        return run_script(param_cmds + sk_cmds + fx, dest_path)
    partial = fallback == 'partial'
    # partial mode builds what it can even when a later feature is unsupported
    try_native = bool(solid_feats) and (partial or not unsupported)
    # in partial mode a base / derived body (Reference) is a feature it cannot rebuild yet
    native_feats = feats if partial else solid_feats

    def record_clean(dropped, errs):
        rep['dropped_sketch_commands'] = len(dropped)
        if dropped:
            rep['dropped_examples'] = [f'{c} {p}: {r[-120:]}' for c, p, r in dropped[:8]]
        if errs:
            rep['sketch_errors'] = errs[:5]

    def split_clean(cleaned):
        n_param = sum(1 for c in cleaned if c['command'] == 'parameters.add')
        return cleaned[:n_param], [c for c in cleaned[n_param:] if c['command'] != 'file.insert_step']

    # Fast path (most parts): no native rebuild possible, so build parameters + sketches + the
    # exact solid in ONE SolidCraft run (sketch commands it refuses are dropped on the way).
    # Importing the exact file reproduces it by construction, so no measuring is needed.
    if not try_native and has_faces:
        ok, errs, dropped, cleaned = run_script_robust(
            param_cmds + sk_cmds + [{'command': 'file.insert_step', 'params': {'path': part.step, 'flatten': True}}],
            dest, keep('step'), literals=literals)
        record_clean(dropped, [e for e in errs if 'insert_step' not in e])
        param_cmds, sk_cmds = split_clean(cleaned)
        if ok and not errs:
            rep['repair'] = repair_open(dest)
            rep.update(result='step+sketches', step_build={'errors': []},
                       unsupported_features=unsupported, feature_problems=[],
                       why_not_native='uses ' + ', '.join(unsupported) if unsupported else 'no solid features')
            with open(dest + '.report.json', 'w', encoding='utf-8') as f:
                json.dump(rep, f, indent=1)
            return rep
    else:
        # clean the parameter + sketch part once and reuse it for every build below
        base = os.path.join(work, 'base.sc')
        ok_base, base_errs, dropped, cleaned = run_script_robust(param_cmds + sk_cmds, base, literals=literals)
        # SolidCraft's own regions of each sketch, to pick Inventor's profiles from them
        if ok_base and try_native and sketches:
            names = [s['name'] for s in sketches.values()]
            for s, r in zip(sketches.values(), query(base, [{'command': 'sketch.inspect', 'params': {'sketch': n}}
                                                            for n in names])):
                if isinstance(r, dict) and isinstance(r.get('profiles'), list):
                    s['sc_profiles'] = r['profiles']
        if ok_base and not base_errs:
            base_sc = base
        record_clean(dropped, base_errs)
        param_cmds, sk_cmds = split_clean(cleaned)

    exact = measure(part.step) if (try_native and has_faces) else None
    rep['exact'] = {'volume_mm3': exact and round(exact['volume'], 3), 'bbox': exact and exact['bbox']}

    fx_cmds, fx_problems = [], []
    stopped_at = None                       # (index in native_feats, why) of the first feature not rebuilt
    if try_native:
        with tempfile.TemporaryDirectory() as td:
            finder, bodies = None, []
            for fi, f in enumerate(native_feats):
                st = f.get('subtype')
                if st in IGNORED_FEATURES:
                    cmd, why = None, 'base / derived body (not rebuilt yet)'
                elif st not in NATIVE_FEATURES:
                    cmd, why = None, f'{st} not supported yet'
                elif st in ('Extrude', 'Revolve'):
                    cmd, why = (part.extrude if st == 'Extrude' else part.revolve)(f, sketches)
                    if cmd and '_to_next' in cmd['params']:
                        tn = cmd['params'].pop('_to_next')
                        state = os.path.join(td, 'state.sc')
                        ok, _ = run_fx(fx_cmds, state)
                        hit = to_next_point(state, bodies, tn['sketch'], tn['profiles'], tn['dir']) if ok else None
                        if hit:
                            cmd['params']['to'] = hit
                            for k in ('direction', 'distance2'):
                                cmd['params'].pop(k, None)
                        else:
                            cmd, why = None, 'To Next: no face found along the extrusion'
                    if cmd and cmd['params'].get('operation') == 'new':
                        bodies.append(f'Body{len(bodies) + 1}')
                        cmd['params']['body_name'] = bodies[-1]
                elif st in ('Fillet', 'Chamfer'):
                    spec, why = (part.fillet_spec if st == 'Fillet' else part.chamfer_spec)(f)
                    cmd = None
                    if spec:
                        if finder is None:
                            finder = EdgeFinder(part.step, td)
                        state = os.path.join(td, 'state.sc')
                        ok, _ = run_fx(fx_cmds, state)
                        groups, used = [], set()
                        for expr in (spec.get('radii') or [spec.get('radius') or spec.get('distance')]):
                            size = part._value(expr)
                            found = finder.changed_edges(state, bodies, size=size, kind=st.lower()) if ok else []
                            found = [(b, p) for b, p in found if tuple(p) not in used]
                            used.update(tuple(p) for _, p in found)
                            if found:
                                groups.append((expr, found))
                        if not groups:
                            why = 'could not find the edges it acted on'
                        else:
                            n_cmd = 0
                            for expr, changed in groups:
                                by_body = {}
                                for b, p in changed:
                                    by_body.setdefault(b, []).append(p)
                                for b, pts in sorted(by_body.items()):
                                    n_cmd += 1
                                    prm = {'edges': pts, 'tangent_chain': False, 'body': b,
                                           'name': f.get('name') if n_cmd == 1 else f'{f.get("name")}_{n_cmd}'}
                                    if st == 'Fillet':
                                        prm['radius'] = expr
                                        fx_cmds.append({'command': 'solid.fillet', 'params': prm})
                                    else:
                                        prm.update({k2: v for k2, v in spec.items()})
                                        fx_cmds.append({'command': 'solid.chamfer', 'params': prm})
                            continue
                elif st == 'Mirror':
                    cmd, why = part.mirror(f, bodies)
                elif st == 'Hole':
                    cmd, why = part.hole(f, sketches)
                    if cmd:
                        hp = cmd['params']
                        sk, d = hp.pop('_sketch'), hp.pop('_dir')
                        g = sk['geo'].get(hp['points'][0])
                        P = sketch_to_world(sk, g[1]) if g and g[0] == 'P' else None
                        state = os.path.join(td, 'state.sc')
                        ok = P is not None and bodies and run_fx(fx_cmds, state)[0]
                        if not ok:
                            cmd, why = None, 'hole: nothing to drill yet'
                        else:
                            n = math.sqrt(sum(x * x for x in d)) or 1.0
                            d = [x / n for x in d]
                            fwd, back = classify_world(state, bodies, [[P[i] + 0.01 * d[i] for i in range(3)],
                                                                       [P[i] - 0.01 * d[i] for i in range(3)]])
                            # SolidCraft drills into the material beside the sketch plane; flip
                            # when Inventor drills the other way
                            if back == 'in' and fwd != 'in':
                                hp['flip'] = True
                            tp = hp.pop('_to_plane', None)
                            if tp:
                                dn = sum(a * b for a, b in zip(d, tp['normal']))
                                if abs(dn) < 1e-9:
                                    cmd, why = None, 'hole: To plane parallel to the hole'
                                else:
                                    t = sum((tp['center'][i] - P[i]) * tp['normal'][i] for i in range(3)) / dn
                                    hp['to'] = [round(P[i] + t * d[i], 6) for i in range(3)]
                            if cmd and hp.pop('_to_face', None):
                                if finder is None:
                                    finder = EdgeFinder(part.step, td)
                                hit = ray_crossing(finder.exact, finder.bodies, P, d) if finder.bodies else None
                                if hit:
                                    hp['depth'] = round(math.dist(P, hit), 6)
                                else:
                                    cmd, why = None, 'hole: To face depth not found on the exact solid'
                else:
                    cmd, why = None, f'{st} not supported'
                if cmd:
                    fx_cmds.append(cmd)
                else:
                    fx_problems.append(f'{f.get("name")}: {why}')
                    stopped_at = (fi, why)
                    break
    rep.update({'unsupported_features': unsupported, 'feature_problems': fx_problems})

    native_ok = False
    if fx_cmds and (not fx_problems or partial):
        ok, errs = run_fx(fx_cmds, dest, keep('native'))
        if partial and errs:
            # a feature SolidCraft refused: keep the tree before it and stop there
            m = STEP_ERR.search(' '.join(errs))
            k = int(m.group(1)) - 1 - (0 if base_sc else len(param_cmds) + len(sk_cmds)) if m else -1
            if 0 <= k < len(fx_cmds):
                def owner(cmd_name):
                    """the feature a command belongs to (a fillet split per body is Name, Name_2 ...)"""
                    for i, f in enumerate(native_feats):
                        n = f.get('name') or ''
                        if cmd_name == n or (cmd_name.startswith(n + '_') and cmd_name[len(n) + 1:].isdigit()):
                            return i
                    return None
                fi = owner(fx_cmds[k]['params'].get('name') or '')
                why = f'SolidCraft refused it: {" ".join(errs)[-160:]}'
                if fi is not None:
                    if stopped_at is None or fi < stopped_at[0]:
                        stopped_at = (fi, why)
                        fx_problems.append(f'{native_feats[fi].get("name")}: {why}')
                    # keep only the commands of the features before it
                    k = next(j for j, c in enumerate(fx_cmds) if owner(c['params'].get('name') or '') == fi)
                    fx_cmds = fx_cmds[:k]
                    ok, errs = run_fx(fx_cmds, dest, keep('native'))
        got = measure(dest) if ok else None
        rep['native'] = {'errors': errs[:25], 'volume_mm3': got and round(got['volume'], 3), 'bbox': got and got['bbox']}
        native_ok = ok and not fx_problems and same(got, exact)
        if partial and ok and not errs:
            rep['exact'] = rep.get('exact') or {}
            if stopped_at is None:
                rep['result'] = 'native' if native_ok else 'native (differs from exact solid)'
            else:
                rep['result'] = 'partial-native'
            if stopped_at is not None:
                f = native_feats[stopped_at[0]]
                rep['stopped_at'] = {'feature': f.get('name'), 'type': f.get('subtype'), 'why': stopped_at[1]}
                rep['not_rebuilt'] = [f'{g.get("name")} ({g.get("subtype")})' for g in native_feats[stopped_at[0]:]]
                rep['why_not_native'] = f'stopped at {f.get("name")} ({f.get("subtype")}): {stopped_at[1]}'[:300]
            elif not native_ok:
                rep['why_not_native'] = 'native rebuild did not match the exact solid'
            with open(dest + '.report.json', 'w', encoding='utf-8') as fh:
                json.dump(rep, fh, indent=1)
            return rep
    if partial and stopped_at is not None and not fx_cmds:
        # the very first feature cannot be rebuilt: parameters + sketches, nothing else
        ok, errs = run_fx([], dest, keep('native'))
        f = native_feats[stopped_at[0]]
        rep.update(result='partial-native (no features)' if ok else 'failed',
                   stopped_at={'feature': f.get('name'), 'type': f.get('subtype'), 'why': stopped_at[1]},
                   not_rebuilt=[f'{g.get("name")} ({g.get("subtype")})' for g in native_feats[stopped_at[0]:]],
                   why_not_native=f'stopped at {f.get("name")} ({f.get("subtype")}): {stopped_at[1]}'[:300],
                   step_build={'errors': errs[:25]})
        with open(dest + '.report.json', 'w', encoding='utf-8') as fh:
            json.dump(rep, fh, indent=1)
        return rep
    if native_ok:
        rep['result'] = 'native'
    else:
        # exact geometry + everything editable that did translate; geometry fallbacks:
        # exact STEP -> faces sewn into solids (FreeCAD) -> surface mesh -> project STL -> none
        base_cmds = list(param_cmds) + list(sk_cmds)
        attempts = []
        if has_faces:
            attempts.append(('step+sketches', {'command': 'file.insert_step', 'params': {'path': part.step, 'flatten': True}}))
        ok, errs, got, result = False, [], None, None
        for label, geo_cmd in attempts:
            ok, errs = run_script(base_cmds + [geo_cmd], dest, keep('step'))
            if ok:
                result = label
                break
        if not ok and has_faces and any('no bodies' in e or 'no solids' in e for e in errs):
            fixed = solidify(part.step, dest)
            rep['solidify'] = fixed
            if fixed.get('route') == 'sewn-solids':
                ok, errs = run_script(base_cmds + [{'command': 'file.insert_step', 'params': {
                    'path': fixed['step'], 'flatten': True}}], dest, keep('step'))
                result = 'sewn-solid+sketches' if ok else None
            elif fixed.get('route') == 'mesh':
                ok, errs = run_script(base_cmds + [{'command': 'file.insert_mesh', 'params': {
                    'path': fixed['stl']}}], dest, keep('step'))
                result = 'mesh+sketches (surfaces only in Inventor file)' if ok else None
        if not ok and stl_hint:
            ok, errs = run_script(base_cmds + [{'command': 'file.insert_mesh', 'params': {'path': stl_hint}}],
                                  dest, keep('step'))
            result = 'project-STL+sketches (no solid stored in Inventor file)' if ok else None
            rep['stl_used'] = stl_hint
        if not ok:
            ok, errs = run_script(base_cmds, dest, keep('step'))
            result = ('parameters+sketches only (no geometry in Inventor file)' if not has_faces
                      else 'parameters+sketches only (geometry could not be imported)') if ok else 'failed'
        rep['step_build'] = {'errors': errs[:25]}
        if ok and result and result.startswith(('step', 'sewn')):
            rep['repair'] = repair_open(dest)
        rep['result'] = result
        if fx_cmds and not fx_problems:
            rep['why_not_native'] = 'native rebuild did not match the exact solid'
        elif unsupported:
            rep['why_not_native'] = 'uses ' + ', '.join(unsupported)
        elif fx_problems:
            rep['why_not_native'] = '; '.join(fx_problems)[:300]
        else:
            rep['why_not_native'] = 'no solid features'
    with open(dest + '.report.json', 'w', encoding='utf-8') as f:
        json.dump(rep, f, indent=1)
    return rep


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('out_dir')
    ap.add_argument('dest')
    ap.add_argument('--name')
    ap.add_argument('--keep-scripts')
    ap.add_argument('--fallback', choices=FALLBACKS, default='solid')
    a = ap.parse_args()
    if a.keep_scripts:
        os.makedirs(a.keep_scripts, exist_ok=True)
    r = translate(a.out_dir, a.dest, a.name, a.keep_scripts, fallback=a.fallback)
    print(json.dumps({k: r[k] for k in ('part', 'result', 'parameters', 'sketches') if k in r}),
          r.get('why_not_native', ''))
