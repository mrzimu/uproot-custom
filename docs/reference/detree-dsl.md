# Detree reader reference

This page is the reference for the Detree reader DSL and the compiler that consumes it. It lists every field, the contract a reader must satisfy, the Python subset the compiler accepts, and what the backend does at run time.

For the guided version, read [Write a Detree reader](../tutorial/write-a-reader.md).

## Status

```{important}
The Detree route is **experimental**. It is the recommended way for a downstream project to add its own readers, and every built-in factory implements it, but the DSL may still change between minor releases.

Detree-VM's official release ships the **Rust** machine only. The Python and C++ machines are development references and are not selectable through the public API.
```

```{note}
A Detree reader is written in Python but never runs as Python: the compiler turns it into module bytes. Two other things are also "Python" and are not this one — Detree's Python executor (`uproot_custom.detree.interp`), which runs a Detree reader's methods for debugging, and the `python` backend, which executes a separate `IReader` implementation. See [choosing a technical route](../concepts/choosing-a-route.md#three-things-called-python).
```

## Declaring a reader

Inherit from `Reader` to declare a Detree reader. The base class collects fields and validates the class automatically. Existing code can keep `@reader` or remove it along with the `reader` import.

```python
import numpy as np

from uproot_custom.detree import Buffer, Reader


class IntListReader(Reader):
    """
    A `uint32` count followed by that many `int32` values.
    """

    # kind="offsets" allows compiler to optimize offset calculations
    offsets = Buffer("q", init=(0,), kind="offsets")
    values = Buffer("i")

    def read(self, stream):
        count = stream.read_uint32()
        self.offsets.append(self.offsets[-1] + count)
        for _ in range(count):
            self.values.append(stream.read_int32())

    def data(self):
        return np.asarray(self.offsets), np.asarray(self.values)
```

`read` is compiled and runs inside the machine. `data` is ordinary Python that runs on the filled buffers, so keep it consistent with your factory's `make_awkward_content` — the same requirement as for a Python or C++ reader.

### Fields

| Field | Purpose |
| ----- | ------- |
| `Const(default, type=..., choices=..., ge=..., le=...)` | a constructor argument fixed for the branch; readable in `read`, never writable |
| `Buffer(type, *, init=(), from_const=None, kind="data")` | a typed output array. `type` is a `struct` typecode (`"i"`), a NumPy dtype (`np.int32`) or a dtype string (`"int32"`), and it is positional — `Buffer(typecode=...)` is not a keyword. `kind="offsets"` marks a buffer of cumulative offsets that begins at `init`. `from_const` takes the typecode from a `Const` field, which is how one class serves every dtype |
| `State(type, init)` | a variable that survives the entries of one basket and returns to `init` when the reader is rebuilt for the next basket; the only kind of attribute a read path may assign. A `State(str, ...)` holds a name slot: a `str` in Python, a string-arena id in the machine, `-1` for none |
| `Child()` | exactly one sub-reader |
| `ChildList()` | an ordered tuple of sub-readers; a `for` loop over it is unrolled |

### The reader contract

When you define a concrete subclass, `Reader` checks the methods it will use, including inherited implementations. It parses the source of each read method once and shares the syntax tree with the compiler. Keep the methods in a `.py` file so their source is available.

- Declare fields instead of overriding `__init__`. Supply field values by name, as in `TArrayReader(name, typecode="d")`.
- Implement `read(self, stream)` and `data(self)`. The latter runs as Python and must be callable as `reader.data()`.
- Use `read_bare(self, stream)` for a nested element without its own header. By default it delegates to `read`.
- The other entry points take `(self, stream, argument)`. By default, `read_many` and `read_until` loop over `read`, and `read_many_bare` loops over `read_bare`.
- Compiled methods must be instance methods. Name the first two parameters `self` and `stream`. Use ordinary positional parameters. Positional-only parameters, keyword-only parameters, `*args` and `**kwargs` are unsupported.
- Field names cannot start with `_`, override inherited fields or collide with entry point names or `data`.
- Assign only to declared `State` fields or `stream.cursor` on the read path. A plain attribute is invisible to the compiled code, and a `Const` cannot be written.

Implement `read_many_memberwise` when the reader can appear in a memberwise-stored container (an element of `vector<T>`, or a key or value of `map<K, V>`). The default one throws at run time rather than silently reading the wrong bytes.

### Abstract readers

Declare an intermediate class with `abstract=True` when it supplies only part of a reader. This is also how to migrate an incomplete base class that previously omitted `@reader`.

```python
from uproot_custom.detree import Buffer, Reader


class IntBuffer(Reader, abstract=True):
    values = Buffer("i")

    def data(self):
        return self.values


class IntReader(IntBuffer):
    def read(self, stream):
        self.values.append(stream.read_int32())
```

An abstract reader collects fields but cannot be instantiated. Each subclass is concrete by default. Mark every incomplete intermediate class with `abstract=True`. The concrete class checks inherited methods against its own fields, so a base method can refer to a `State` declared by the subclass.

## The compilable subset

`read`, `read_bare`, `read_many`, `read_many_bare`, `read_until`, and `read_many_memberwise` are compiled from source, so they must stay within a small subset of Python:

| Allowed | What |
| ------- | ---- |
| statements | `if`/`else`, `while`, `for _ in range(n)`, `for child in self.<ChildList>`, `with stream.check_nbytes():`, `assert`, `pass`, assignment to a local, a `State`, or `stream.cursor` |
| integer and boolean expressions | `+ - * // / % << >> & \| ^ ~`, unary `-`, comparisons, `if` expression, `and`/`or`/`not` in conditions, `bool()`, `int()` |
| buffers | `buf.append(x)`, `len(buf)`, `buf[-1]` |
| stream | the scalar `read_*` methods, `read_into`, `read_bulk`, `read_fNBytes`, `read_fVersion`, `read_null_terminated_string`, `read_TString`, `skip_TString`, `skip` and the `skip_*` helpers, `next_offset_after`, `check_nbytes_start`, `check_nbytes_end`, `cursor`, `entries`, `initial_cursor_position`, `has_ref`, `ref_*`, `set_*_ref`, `check_class_name` |
| names | module-level `int` and `bool` constants, e.g. `kByteCountMask` |

| Not allowed | Reason |
| ----------- | ------ |
| imports, `try`, `raise`, `del`, `global`, `lambda`, comprehensions, generators | no bytecode for them; report a bad record with `assert` instead of `raise` |
| `with`, except `with stream.check_nbytes():` | a counted region is machine state, so it needs no exception path; every other block would |
| dict, set, or list literals, starred expressions | ditto |
| `print`, numpy, `isinstance`, `getattr`, calls into arbitrary functions or stored bound methods | run outside the machine |
| `self.<attr>` where `attr` is not a declared field | invisible to the compiled code |
| chained assignment; `for` over anything but `range()` or a declared `ChildList` | not compiled |
| string ordering (`<`, `>`) | only `==` and `!=` on names |
| buffer typecodes `l` and `L` | platform-dependent; use a fixed-width code |

A construct outside the subset fails with `ReaderContractError` (when the class is defined) or `UnsupportedNode` (when the reader is compiled), naming the method and the offending line. Rewrite the reader, or take the [Python + C++ route](../advanced/index.md); there is no fallback for a reader the compiler rejects.

### Strings and names

`stream.read_null_terminated_string()` and `stream.read_TString()` return an interned name: a `str` in Python, and an id into the machine's string arena in the compiled module. Store it in a `State(str, ...)`, compare it with `==`/`!=` against a string, or pass it to `stream.check_class_name()`. `len()` applies to buffers only, so a reader that needs the character count reads the bytes into a `Buffer("B")` with `read_bulk` instead. `data()` runs after the run and sees the decoded `str` for a string state.

`read_TString` compiles to `SREAD_TSTR`, which reads ROOT's `1`-byte length (or `0xFF` followed by a `uint32`) and interns the characters; a length past the end of the event fails the run. `stream.skip_TString()` consumes the same layout without interning anything, for a name the reader does not need. A read whose value is discarded still consumes its bytes, so `stream.read_TString()` on its own is also a valid way to skip a name; `skip_TString()` says so more clearly.

## Counted regions

A ROOT object framed by its byte count declares how many bytes follow it. Write the frame as a `with` block and the machine checks where it ends:

```python
from uproot_custom.detree import ChildList, Reader


class TSimpleObjectReader(Reader):
    elements = ChildList()

    def read(self, stream):
        with stream.check_nbytes():
            version = stream.read_fVersion()
            if version == 0:
                stream.skip(4)
            for element in self.elements:
                element.read(stream)

    def data(self):
        return [element.data() for element in self.elements]
```

The block compiles to `FNB_BEGIN` and `FNB_END`: the machine reads the masked `fNBytes`, keeps the end position on a stack of its own, and fails the run when the cursor is somewhere else at the end of the block. The message names your reader, and the machine appends both positions.

Two rules come with it:

- a `return` inside the region is rejected when the reader is compiled, because a compiled reader has no exit path that would close the frame;
- `check_nbytes_start()` and `check_nbytes_end()` are the explicit form of the same pair, for a reader whose control flow does not fit one block. `check_nbytes_end(end_pos)` takes the position instead of popping the stack, which is what a pointer reader needs when it computes the end from a tag rather than from an `fNBytes`.

## How compilation works

```{mermaid}
flowchart TB
    F["Factory"] --> R["detree reader tree"]
    R --> C["compile_reader"]
    C --> M["Detree module"]
    M --> VM["Detree machine"]
    VM --> B["buffers and state"]
    B --> D["Reader.data()"]
    D --> A["awkward content"]
```

Every backend shares the same `Factory`: it decides which reader to build and how the raw data becomes an awkward array. Only the byte-level reader differs, so a branch decodes to the same array on every backend.

The reader is *declarative*. It declares its output buffers, per-basket state, constants, and sub-readers as fields; its `read` method is ordinary Python source that the compiler turns into bytecode. Nothing in `read` runs as Python during a read — `data` does, once per basket, to turn the filled buffers into the tuple, list, or arrays your factory consumes.

## Limitations

### A branch is compiled or it is not

There is no fallback to another backend. When a factory cannot build a Detree reader, the first read raises

```{code-block} console
NotImplementedError: <Factory> does not implement build_detree_reader; use a
different reader backend
```

The failure is deliberate: a silent switch would make a benchmark, or a bug report, describe a machine that never ran. Select another backend for that read instead.

Note that the failure happens on the first read, not when the file is opened: the interpretation and its awkward form are built before the factory is asked for a reader.

### Awkward arrays only

All reader backends decode through `AsCustom`, which requires the awkward library. Reading with `library="np"` or `library="pd"` raises

```{code-block} console
AssertionError: Only awkward arrays are supported
```

Keep the default (`library="ak"`), or convert the awkward array afterwards.

### Compiling once, then reusing the module

Compiling costs far more than reading one basket: on the fixtures here a two-class reader tree takes about 6 ms to compile and about 0.1 ms to load back. The module bytes are therefore kept in three places, so the cost is paid at most once per reader structure and cache generation:

- on the interpretation, which compiles once per branch;
- in `uproot_custom.detree.cache`, keyed by the reader's structural signature (`uproot_custom.detree.compiler.frontend.describe_reader`), which is shared by every branch in the process with the same reader structure;
- in one file per module under `__pycache__/detree/`, beside the package, so a later process reads the bytes instead of compiling them. The default location is resolved through `importlib.util.cache_from_source`, so `PYTHONPYCACHEPREFIX` applies to it the way it does to `.pyc` files.

An entry file is named `<generation>-<key>.mod`. The key hashes the structural signature together with the source files of the reader classes and of their bases, because a signature names a class but not a method body and a method may be inherited. The generation hashes everything else that decides what a module looks like: the compiler's own source, both package versions, the ISA version, `DETREE_OPT` and the interpreter's cache tag — plus Detree's source files when Detree is installed as an editable checkout, which keeps one version string while its code changes. An entry built by other code is therefore never read, and `store` deletes every file of another generation the first time it writes in a process, so the directory holds the current generation instead of growing with each upgrade.

| Variable | Effect |
| -------- | ------ |
| `UPROOT_CUSTOM_DETREE_CACHE=0` | keep the modules in memory only |
| `UPROOT_CUSTOM_DETREE_CACHE_DIR=<path>` | write the entries elsewhere, for example a directory that several environments running the same versions share. Environments of different versions take turns pruning each other's files; each still compiles a tree once per process. |

A read-only install loses only the disk level: the write failure is counted, never raised. `uproot_custom.detree.cache.STATS` reports `hits`, `misses`, `disk_hits`, `writes`, `read_errors` and `write_errors`, and `cache.clear_disk()` empties the directory — `find . -name __pycache__ -delete` clears it with the rest of the bytecode caches.

The reader itself is rebuilt per basket, and a fresh machine is built from the cached module bytes for every run, so arrays returned by an earlier basket are never overwritten by a later one.

## Errors

| Error | Raised when |
| ----- | ----------- |
| `ReaderContractError` | a class breaks the reader contract at definition time, method source is unavailable, or code tries to instantiate an abstract reader |
| `UnsupportedNode` | a method uses a construct outside the compilable subset, a helper has an unsupported signature, or the compiler received an invalid reader |
| `NotImplementedError` | the selected backend's `build_*_reader` method is missing |
| `detree.spec.errors.AssertionFailed` | an `assert` in a read path failed, or a counted region did not end where its `fNBytes` said. The machine appends `(expected N, got M)` to a frame message; the rest is yours. The exception also carries `function`, `ip` and `cursor` |
| `detree.spec.errors.InvalidByteCount` | a byte count was read that lacks `kByteCountMask` — the read is out of step with the bytes, usually one field too early or too late |
| `detree.spec.errors.StreamUnderflow` | the read asked for more bytes than the entry holds |
| `detree.spec.errors.ReadLengthMismatch` | the read did not end on the entry's offset (`event N: expected X bytes, read Y`), or an entry offset is missing |

The last four come from the machine and are subclasses of `detree.spec.errors.DetreeError`. Under the Python executor, `uproot_custom.detree.interp`, the same reader raises plain `AssertionError` and `ValueError` instead, without the `function`/`ip`/`cursor` fields — that difference is the quickest way to tell which executor produced an error.

## See also

- [Write a Detree reader](../tutorial/write-a-reader.md) — the guided version of this page.
- [Debug a reader](../tutorial/debug-a-reader.md) — the two executors, module dumps, and common problems.
- [The Python + C++ route](../advanced/index.md) — what to do when the subset is too small.
