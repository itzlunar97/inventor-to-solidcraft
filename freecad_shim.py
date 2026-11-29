"""
freecad_shim.py - lets InventorLoader's file readers (vendor/InventorLoader) run on plain Python.

The readers only need a little of FreeCAD while decoding a file: Vector / Matrix / Rotation /
Placement / BoundBox values, Console logging and ParamGet preferences. Those are implemented
here. Everything else they import (Part, Sketcher, Draft, Qt, FreeCADGui ...) is used only to
build FreeCAD documents or GUI, which this tool never does; those modules become inert
stand-ins so importing works. Calling the B-rep builders (Part.BSplineSurface ...) under the
shim gives nothing useful, so the exact solid comes from another route (see il_decode.py).

    import freecad_shim; freecad_shim.install()   # only installs when FreeCAD is not importable
"""
import math, os, sys, types

LOG = {'errors': [], 'warnings': 0, 'messages': 0}


# ------------------------------------------------------------------ values the readers use
class Vector:
    __slots__ = ('x', 'y', 'z')

    def __init__(self, x=0.0, y=0.0, z=0.0):
        if isinstance(x, (Vector, list, tuple)):
            v = list(x)[:3] + [0.0] * (3 - len(list(x)[:3]))
            x, y, z = v
        self.x, self.y, self.z = float(x), float(y), float(z)

    def __iter__(self):
        return iter((self.x, self.y, self.z))

    def __getitem__(self, i):
        return (self.x, self.y, self.z)[i]

    def __len__(self):
        return 3

    def __add__(self, o):
        return Vector(self.x + o.x, self.y + o.y, self.z + o.z)

    def __sub__(self, o):
        return Vector(self.x - o.x, self.y - o.y, self.z - o.z)

    def __neg__(self):
        return Vector(-self.x, -self.y, -self.z)

    def __mul__(self, o):
        if isinstance(o, Vector):          # FreeCAD: Vector * Vector is the dot product
            return self.dot(o)
        return Vector(self.x * o, self.y * o, self.z * o)

    __rmul__ = __mul__

    def __truediv__(self, f):
        return Vector(self.x / f, self.y / f, self.z / f)

    def __eq__(self, o):
        return isinstance(o, Vector) and (self - o).Length < 1e-7

    def __hash__(self):
        return hash((round(self.x, 7), round(self.y, 7), round(self.z, 7)))

    def __repr__(self):
        return f'Vector ({self.x!r}, {self.y!r}, {self.z!r})'

    @property
    def Length(self):
        return math.sqrt(self.x * self.x + self.y * self.y + self.z * self.z)

    def dot(self, o):
        return self.x * o.x + self.y * o.y + self.z * o.z

    def cross(self, o):
        return Vector(self.y * o.z - self.z * o.y, self.z * o.x - self.x * o.z, self.x * o.y - self.y * o.x)

    def add(self, o):
        return self + o

    def sub(self, o):
        return self - o

    def multiply(self, f):               # FreeCAD scales in place and returns self
        self.x, self.y, self.z = self.x * f, self.y * f, self.z * f
        return self

    def scale(self, a, b, c):
        self.x, self.y, self.z = self.x * a, self.y * b, self.z * c
        return self

    def normalize(self):
        n = self.Length
        if n > 0:
            self.x, self.y, self.z = self.x / n, self.y / n, self.z / n
        return self

    def negative(self):
        return -self

    def getAngle(self, o):
        n = self.Length * o.Length
        return math.acos(max(-1.0, min(1.0, self.dot(o) / n))) if n else 0.0

    def distanceToPoint(self, o):
        return (self - o).Length

    def isEqual(self, o, tol):
        return (self - o).Length <= tol


class Vector2d:
    __slots__ = ('x', 'y')

    def __init__(self, x=0.0, y=0.0):
        if isinstance(x, (Vector2d, Vector, list, tuple)):
            x, y = list(x)[:2]
        self.x, self.y = float(x), float(y)

    def __iter__(self):
        return iter((self.x, self.y))

    def __getitem__(self, i):
        return (self.x, self.y)[i]

    def __add__(self, o):
        return Vector2d(self.x + o.x, self.y + o.y)

    def __sub__(self, o):
        return Vector2d(self.x - o.x, self.y - o.y)

    def __mul__(self, o):
        if isinstance(o, Vector2d):
            return self.x * o.x + self.y * o.y
        return Vector2d(self.x * o, self.y * o)

    __rmul__ = __mul__

    @property
    def Length(self):
        return math.hypot(self.x, self.y)

    def __repr__(self):
        return f'Vector2 ({self.x!r}, {self.y!r})'


class Matrix:
    def __init__(self, *a):
        v = list(a[0].A) if a and isinstance(a[0], Matrix) else [float(x) for x in a]
        ident = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1]
        self.A = v + ident[len(v):] if len(v) < 16 else v[:16]

    def __getattr__(self, n):           # A11 .. A44
        if len(n) == 3 and n[0] == 'A' and n[1:].isdigit():
            return self.A[(int(n[1]) - 1) * 4 + int(n[2]) - 1]
        raise AttributeError(n)

    def __mul__(self, o):
        if isinstance(o, Vector):
            return self.multVec(o)
        a, b = self.A, o.A
        return Matrix(*[sum(a[r * 4 + k] * b[k * 4 + c] for k in range(4)) for r in range(4) for c in range(4)])

    def multVec(self, v):
        a = self.A
        return Vector(a[0] * v.x + a[1] * v.y + a[2] * v.z + a[3],
                      a[4] * v.x + a[5] * v.y + a[6] * v.z + a[7],
                      a[8] * v.x + a[9] * v.y + a[10] * v.z + a[11])

    def __repr__(self):
        return 'Matrix (' + ', '.join(repr(x) for x in self.A) + ')'


class Rotation:
    """quaternion (x, y, z, w) as InventorLoader builds it; also axis+angle or a Matrix."""

    def __init__(self, *a):
        if len(a) == 4:
            self.Q = tuple(float(x) for x in a)
        elif len(a) == 2 and isinstance(a[0], Vector):
            ax, ang = Vector(a[0]).normalize(), math.radians(a[1])
            s = math.sin(ang / 2)
            self.Q = (ax.x * s, ax.y * s, ax.z * s, math.cos(ang / 2))
        else:
            self.Q = (0.0, 0.0, 0.0, 1.0)

    @property
    def Angle(self):
        return 2 * math.acos(max(-1.0, min(1.0, self.Q[3])))

    @property
    def Axis(self):
        s = math.sqrt(max(0.0, 1 - self.Q[3] ** 2))
        return Vector(0, 0, 1) if s < 1e-12 else Vector(self.Q[0] / s, self.Q[1] / s, self.Q[2] / s)

    def __repr__(self):
        return 'Rotation (%r, %r, %r, %r)' % self.Q


class Placement:
    def __init__(self, base=None, rotation=None, *a):
        self.Base = Vector(base) if base is not None and not isinstance(base, Matrix) else Vector()
        self.Rotation = rotation if isinstance(rotation, Rotation) else Rotation()

    def __repr__(self):
        return f'Placement [Pos={self.Base!r}, Rot={self.Rotation!r}]'


class BoundBox:
    def __init__(self, *a):
        if len(a) == 2:
            lo, hi = Vector(a[0]), Vector(a[1])
        elif len(a) == 6:
            lo, hi = Vector(*a[:3]), Vector(*a[3:])
        else:
            lo, hi = Vector(), Vector()
        self.XMin, self.YMin, self.ZMin = lo
        self.XMax, self.YMax, self.ZMax = hi

    def __repr__(self):
        return (f'BoundBox ({self.XMin}, {self.YMin}, {self.ZMin}, {self.XMax}, {self.YMax}, {self.ZMax})')


class _Console:
    """InventorLoader's log calls; errors are kept (status.json shows them), the rest dropped."""

    def PrintError(self, msg, *a):
        if len(LOG['errors']) < 200:
            LOG['errors'].append(str(msg).strip()[:300])

    def PrintWarning(self, msg, *a):
        LOG['warnings'] += 1

    def PrintMessage(self, msg, *a):
        LOG['messages'] += 1

    PrintLog = PrintMessage


class _Params:
    """ParamGet group: every preference reads as its default (the readers' own defaults)."""

    def __init__(self):
        self.v = {}

    def _get(self, k, d):
        return self.v.get(k, d)

    def GetBool(self, k, d=False):
        return self._get(k, d)

    def GetInt(self, k, d=0):
        return self._get(k, d)

    def GetUnsigned(self, k, d=0):
        return self._get(k, d)

    def GetFloat(self, k, d=0.0):
        return self._get(k, d)

    def GetString(self, k, d=''):
        return self._get(k, d)

    def _set(self, k, v):
        self.v[k] = v

    SetBool = SetInt = SetUnsigned = SetFloat = SetString = _set

    def GetGroup(self, name):
        return _param(name)


_PARAMS = {}


def _param(path):
    return _PARAMS.setdefault(path, _Params())


# ------------------------------------------------------------------- inert stand-ins
class _StubMeta(type):
    """A stand-in class: any attribute is another stand-in class, so it can be subclassed,
    called, used in isinstance() (never true for a real value) and in Qt flag arithmetic."""

    def __getattr__(cls, name):
        if name.startswith('__'):
            raise AttributeError(name)
        sub = _StubMeta(name, (_Stub,), {})
        type.__setattr__(cls, name, sub)
        return sub

    def __or__(cls, o):
        return cls

    __ror__ = __and__ = __rand__ = __or__


class _Stub(metaclass=_StubMeta):
    def __init__(self, *a, **k):
        pass

    def __getattr__(self, name):
        if name.startswith('__'):
            raise AttributeError(name)
        return _Stub()

    def __call__(self, *a, **k):
        return _Stub()

    def __bool__(self):
        return False

    def __iter__(self):
        return iter(())

    def __len__(self):
        return 0

    def __int__(self):                    # e.g. a thumbnail QPixmap's width() in a log line
        return 0

    __index__ = __int__

    def __float__(self):
        return 0.0

    def __str__(self):
        return ''

    def __or__(self, o):
        return self

    __ror__ = __and__ = __rand__ = __or__


def _stub_module(name, names=()):
    m = types.ModuleType(name)
    m.__file__ = __file__
    m.__shim__ = True

    def __getattr__(n):
        if n.startswith('__'):
            raise AttributeError(n)
        c = _StubMeta(n, (_Stub,), {})
        setattr(m, n, c)
        return c
    m.__getattr__ = __getattr__
    for n in names:                      # names a "from X import *" must deliver
        setattr(m, n, _StubMeta(n, (_Stub,), {}))
    m.__all__ = list(names)
    return m


QT_NAMES = ('QAbstractItemView', 'QAbstractTableModel', 'QApplication', 'QByteArray', 'QIcon',
            'QInputDialog', 'QMessageBox', 'QModelIndex', 'QObject', 'QPixmap', 'QPushButton',
            'QVariant', 'Qt', 'QWidget', 'QDialog', 'QTableView', 'QHeaderView', 'QCursor')


def _freecad_module(app_data):
    fc = types.ModuleType('FreeCAD')
    fc.__shim__ = True
    fc.Vector, fc.Matrix, fc.Rotation, fc.Placement, fc.BoundBox = Vector, Matrix, Rotation, Placement, BoundBox
    fc.Console = _Console()
    fc.ParamGet = _param
    fc.GuiUp = False
    fc.ActiveDocument = None
    base = types.ModuleType('FreeCAD.Base')
    base.Vector, base.Matrix, base.Rotation, base.Placement, base.BoundBox = Vector, Matrix, Rotation, Placement, BoundBox
    base.Vector2d = fc.Vector2d = Vector2d
    fc.Base = base
    fc.ConfigGet = lambda key, *a: {'BuildVersionMajor': '1', 'BuildVersionMinor': '0',
                                    'BuildRevision': 'shim'}.get(key, '')
    fc.getUserAppDataDir = lambda: app_data
    fc.getHomePath = lambda: app_data
    fc.Version = lambda: ['1', '0', '0', 'shim']

    def _no_doc(*a, **k):
        raise RuntimeError('freecad_shim: FreeCAD documents are not available without FreeCAD')
    fc.newDocument = fc.getDocument = fc.setActiveDocument = _no_doc
    fc.addImportType = fc.addExportType = lambda *a, **k: None
    return fc, base


def freecad_available():
    if 'FreeCAD' in sys.modules:
        return not getattr(sys.modules['FreeCAD'], '__shim__', False)
    try:
        import importlib.util
        return importlib.util.find_spec('FreeCAD') is not None
    except Exception:
        return False


def install(app_data=None):
    """put the stand-ins into sys.modules (no-op when the real FreeCAD is importable).
    Returns True when the shim is in use."""
    if freecad_available():
        return False
    fc, base = _freecad_module(app_data or os.path.dirname(os.path.abspath(__file__)))
    sys.modules['FreeCAD'] = fc
    sys.modules['FreeCAD.Base'] = base
    for n in ('FreeCADGui', 'Part', 'Draft', 'Mesh', 'Sketcher', 'ImportGui', 'PartDesign',
              'SheetMetalBaseCmd', 'SheetMetalCmd', 'SheetMetalBend', 'SheetMetalFoldCmd',
              'SheetMetalUnfolder', 'DraftGui', 'SketcherGui'):
        sys.modules.setdefault(n, _stub_module(n))
    pyside = _stub_module('PySide')
    pyside.__path__ = []
    for sub in ('QtCore', 'QtGui', 'QtWidgets'):
        m = _stub_module(f'PySide.{sub}', QT_NAMES)
        setattr(pyside, sub, m)
        sys.modules[f'PySide.{sub}'] = m
    sys.modules['PySide'] = pyside
    return True
