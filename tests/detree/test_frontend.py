"""
The native frontend: reader trees -> detree-vm IR -> optimized module bytes.
"""

from __future__ import annotations

import detree
import pytest

from uproot_custom.detree import builtin, decl, reader
from uproot_custom.detree.compiler import frontend
from uproot_custom.detree.compiler.frontend import (
    UnsupportedNode,
    compile_reader,
    describe_reader,
)
from uproot_custom.detree.decl import Buffer, Reader, State


def _prim(name="p", typecode="i"):
    return builtin.PrimitiveReader(name, typecode=typecode)


#: one reader of every built-in kind, built fresh for each test
READERS = {
    "primitive": lambda: _prim(),
    "tobject": lambda: builtin.TObjectReader("t", keep_data=True),
    "tstring": lambda: builtin.TStringReader("s", with_header=False),
    "stlstring": lambda: builtin.STLStringReader("s", with_header=True),
    "tarray": lambda: builtin.TArrayReader("a", typecode="d"),
    "stlseq": lambda: builtin.STLSeqReader("v", with_header=True, element=_prim("e")),
    "stlmap": lambda: builtin.STLMapReader(
        "m", with_header=True, key=_prim("k"), value=_prim("v", "d")
    ),
    "group": lambda: builtin.GroupReader("g", elements=[_prim("a"), _prim("b", "B")]),
    "anyclass": lambda: builtin.AnyClassReader("c", elements=[_prim("a")]),
    "anypointer": lambda: builtin.AnyPointerReader("p", element=builtin.EmptyReader("e")),
    "cstyle": lambda: builtin.CStyleArrayReader("c", flat_size=3, element=_prim("e")),
    "cstyle_jagged": lambda: builtin.CStyleArrayReader("c", flat_size=-1, element=_prim("e")),
    "empty": lambda: builtin.EmptyReader("e"),
}


def _ops_of(raw, name):
    """
    The opcodes of one function of a compiled module.
    """
    module = detree.spec.module.Module.from_bytes(raw)
    function = next(func for func in module.funcs if func.name == name)
    return [ins.op for ins in module.code[function.code_off : function.end]]


@pytest.mark.parametrize("name", sorted(READERS))
def test_every_builtin_reader_compiles_and_validates(name):
    raw, signature = compile_reader(READERS[name]())

    assert isinstance(raw, bytes) and raw
    assert raw[:4] == detree.spec.isa.MAGIC
    assert isinstance(signature, str) and signature

    module = detree.spec.module.Module.from_bytes(raw)
    detree.spec.validate.validate_module(module)


def test_compile_reader_is_deterministic():
    first, first_signature = compile_reader(_prim())
    second, second_signature = compile_reader(_prim())

    assert first == second
    assert first_signature == second_signature


def test_structurally_equal_trees_share_a_signature():
    assert describe_reader(_prim()) == describe_reader(_prim())
    assert describe_reader(_prim("other")) == describe_reader(_prim())


def test_the_root_read_function_is_the_entry():
    raw, _ = compile_reader(_prim())
    module = detree.spec.module.Module.from_bytes(raw)

    assert module.funcs[module.entry].name == "root.read"


def test_every_entry_point_is_generated(monkeypatch):
    # The frontend emits every entry point; the optimizer then drops the
    # ones a branch cannot reach, so this asserts on the unoptimized module.
    monkeypatch.setenv("DETREE_OPT", "0")
    raw, _ = compile_reader(_prim())
    module = detree.spec.module.Module.from_bytes(raw)

    assert {func.name for func in module.funcs} >= {
        "root.read",
        "root.read_bare",
        "root.read_many",
        "root.read_many_bare",
        "root.read_until",
        "root.read_many_memberwise",
    }


def test_detree_optimizer_fuses_a_read_append():
    raw, _ = compile_reader(_prim(typecode="d"))
    module = detree.spec.module.Module.from_bytes(raw)

    read = next(func for func in module.funcs if func.name == "root.read")
    operators = [ins.op for ins in module.code[read.code_off : read.end]]
    assert detree.spec.isa.Op.READ_APPEND in operators


def test_the_module_declares_the_reader_buffers():
    raw, _ = compile_reader(_prim(typecode="d"))
    module = detree.spec.module.Module.from_bytes(raw)

    assert [decl.dtype for decl in module.buffers] == ["float64"]
    assert module.buffers[0].kind == detree.spec.isa.BufferKind.DATA


def test_offsets_buffers_keep_their_kind():
    reader = builtin.STLSeqReader("v", with_header=True, element=_prim("e"))
    raw, _ = compile_reader(reader)
    module = detree.spec.module.Module.from_bytes(raw)

    offsets = next(decl for decl in module.buffers if decl.name.endswith(":offsets"))
    assert offsets.kind == detree.spec.isa.BufferKind.OFFSETS
    assert offsets.dtype == "int64"


def test_compile_reader_delegates_to_detree_compile(monkeypatch):
    calls = []
    original = frontend.detree_compile

    def wrapped(program):
        calls.append(program)
        return original(program)

    monkeypatch.setattr(frontend, "detree_compile", wrapped)
    compile_reader(_prim())

    assert len(calls) == 1
    assert isinstance(calls[0], detree.ir.nodes.Program)


def test_validation_and_compilation_share_one_parse_per_method(monkeypatch):
    sources = []
    getsource = decl.inspect.getsource

    def record_source(function):
        sources.append(function)
        return getsource(function)

    monkeypatch.setattr(decl.inspect, "getsource", record_source)

    class _Base(Reader, abstract=True):
        values = Buffer("i")

        def read(self, stream):
            self.values.append(stream.read_int32())

    class _Concrete(_Base):
        def data(self):
            return self.values

    @reader
    class _Legacy(_Concrete):
        pass

    assert sources == [_Base.read]
    raw, _ = compile_reader(_Concrete("x"))
    assert compile_reader(_Legacy("x"))[0] == raw
    assert sources == [_Base.read]


def test_bad_helper_signature_is_reported_as_unsupported_node():
    class _BadHelper(builtin.PrimitiveReader):
        def read(self, stream):
            self._helper(stream)

        def _helper(self, stream, *, required):
            pass

    with pytest.raises(UnsupportedNode, match=r"_BadHelper._helper: expected .* at root"):
        compile_reader(_BadHelper("x"))


# -- counted regions -----------------------------------------------------------
def test_the_counted_context_compiles_to_a_frame_pair():
    class _Counted(Reader):
        values = Buffer("i")

        def read(self, stream):
            with stream.check_nbytes():
                self.values.append(stream.read_int32())

        def data(self):
            return None

    raw, _ = compile_reader(_Counted("c"))
    operators = _ops_of(raw, "root.read")

    assert detree.spec.isa.Op.FNB_BEGIN in operators
    assert detree.spec.isa.Op.FNB_END in operators


def test_the_explicit_pair_compiles_to_a_frame_and_a_cursor_check():
    class _Pair(Reader):
        values = Buffer("i")

        def read(self, stream):
            end_pos = stream.read_uint32()
            stream.check_nbytes_start()
            self.values.append(stream.read_int32())
            stream.check_nbytes_end()
            stream.check_nbytes_end(end_pos)

        def data(self):
            return None

    raw, _ = compile_reader(_Pair("p"))
    operators = _ops_of(raw, "root.read")

    assert operators.count(detree.spec.isa.Op.FNB_BEGIN) == 1
    assert operators.count(detree.spec.isa.Op.FNB_END) == 1
    assert detree.spec.isa.Op.ASSERT_CURSOR_EQ in operators


def test_a_return_inside_a_counted_region_is_refused():
    class _EarlyReturn(Reader):
        values = Buffer("i")

        def read(self, stream):
            with stream.check_nbytes():
                if stream.read_uint32() == 0:
                    return
                self.values.append(stream.read_int32())

        def data(self):
            return None

    with pytest.raises(UnsupportedNode, match="return inside a counted region"):
        compile_reader(_EarlyReturn("c"))


def test_check_nbytes_end_without_a_start_is_refused():
    class _Orphan(Reader):
        values = Buffer("i")

        def read(self, stream):
            stream.check_nbytes_end()

        def data(self):
            return None

    with pytest.raises(UnsupportedNode, match="no open counted region"):
        compile_reader(_Orphan("c"))


def test_check_nbytes_start_is_refused_in_a_condition():
    class _Conditional(Reader):
        values = Buffer("i")

        def read(self, stream):
            if stream.check_nbytes_start() > 0:
                self.values.append(stream.read_int32())

        def data(self):
            return None

    with pytest.raises(UnsupportedNode, match="cannot be used in a condition"):
        compile_reader(_Conditional("c"))


# -- strings -------------------------------------------------------------------
def test_read_tstring_compiles_to_one_opcode():
    class _TString(Reader):
        value = State(str, "")

        def read(self, stream):
            self.value = stream.read_TString()

        def data(self):
            return self.value

    raw, _ = compile_reader(_TString("s"))
    operators = _ops_of(raw, "root.read")

    assert operators.count(detree.spec.isa.Op.SREAD_TSTR) == 1


def test_a_tstring_can_be_compared_with_a_name():
    class _Named(Reader):
        value = State(str, "")
        values = Buffer("i")

        def read(self, stream):
            self.value = stream.read_TString()
            self.values.append(int(self.value == "x"))

        def data(self):
            return None

    raw, _ = compile_reader(_Named("n"))
    operators = _ops_of(raw, "root.read")

    assert detree.spec.isa.Op.SREAD_TSTR in operators
    assert detree.spec.isa.Op.STR_EQ in operators


def test_skip_tstring_compiles_to_one_opcode():
    class _Skipped(Reader):
        values = Buffer("i")

        def read(self, stream):
            stream.skip_TString()
            self.values.append(stream.read_int32())

        def data(self):
            return self.values

    raw, _ = compile_reader(_Skipped("s"))
    operators = _ops_of(raw, "root.read")

    assert operators.count(detree.spec.isa.Op.SKIP_TSTR) == 1


def test_a_discarded_read_compiles_to_its_skip(monkeypatch):
    # A read whose value nobody uses still consumes bytes; dropping the
    # expression left the cursor one field behind and broke the frame check.
    # Asserted unoptimized: the optimizer fuses a skip into the read after it.
    monkeypatch.setenv("DETREE_OPT", "0")

    class _Discarded(Reader):
        values = Buffer("i")

        def read(self, stream):
            stream.read_TString()
            stream.read_uint32()
            self.values.append(stream.read_int32())

        def data(self):
            return self.values

    raw, _ = compile_reader(_Discarded("d"))
    operators = _ops_of(raw, "root.read")

    assert operators.count(detree.spec.isa.Op.SKIP_TSTR) == 1
    assert operators.count(detree.spec.isa.Op.SKIP) == 1
