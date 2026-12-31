"""
What a service offers, and under which names.

A service offers the public methods of its class and the functions given to
it (``callbacks=[...]``, ``@service.callback``).  ``service._daffi_methods()`` lists
them by method name; :class:`HostedServices` holds the services of one node
with their methods by full name, ``<service_name>.<method>``.

Nothing here opens a connection.
"""

from __future__ import annotations

import threading
import warnings

import pytest

from daffi import Service, ServiceGroup, local
from daffi._service_base import HostedServices
from daffi._workers import WorkerThreads
from daffi.aio import AsyncService, AsyncServiceGroup
from daffi.exceptions import InitializationError
from daffi.registry._executor import Executor


@pytest.fixture(params=[Service, AsyncService])
def base(request) -> type:
    """The class to inherit from; both follow the same rules."""
    return request.param


@pytest.fixture
def hosted():
    """The services of a node that is never started."""
    services = HostedServices(WorkerThreads)
    yield services
    services.close()


def _threads(service_name: str) -> "list[threading.Thread]":
    prefix = f"daffi-{service_name}-"
    return [t for t in threading.enumerate() if t.name.startswith(prefix)]


def _join_all(threads: "list[threading.Thread]") -> None:
    for thread in threads:
        thread.join(5)
        assert not thread.is_alive(), f"{thread.name} still runs"


# ══════════════════════════════════════════════════════════════════════════════
# Functions given to a service
# ══════════════════════════════════════════════════════════════════════════════


class TestFunctions:
    """``Service(name, callbacks=[...])`` and ``@service.callback``."""

    def test_decorator_offers_under_the_function_name(self, base):
        service = base("calc")

        @service.callback
        def my_add(a: int, b: int) -> int:
            return a + b

        assert list(service._daffi_methods()) == ["my_add"]
        assert service._daffi_methods()["my_add"](2, 3) == 5

    def test_decorator_returns_the_function_unchanged(self, base):
        def my_sub(a: int, b: int) -> int:
            return a - b

        assert base("calc").callback(my_sub) is my_sub

    def test_callbacks_argument(self, base):
        def fn_alpha() -> str:
            return "alpha"

        def fn_beta() -> str:
            return "beta"

        methods = base("names", callbacks=[fn_alpha, fn_beta])._daffi_methods()
        assert {name: fn() for name, fn in methods.items()} == {
            "fn_alpha": "alpha",
            "fn_beta": "beta",
        }

    def test_callbacks_may_be_any_iterable(self, base):
        def one():
            return 1

        assert list(base("x", callbacks=(f for f in [one]))._daffi_methods()) == ["one"]

    def test_bound_method_of_another_object(self, base):
        class Store:
            def __init__(self, value):
                self.value = value

            def read(self):
                return self.value

        service = base("store", callbacks=[Store(7).read])
        assert service._daffi_methods()["read"]() == 7

    def test_services_do_not_share_functions(self, base):
        first, second = base("first"), base("second")

        @first.callback
        def only_here():
            pass

        assert list(first._daffi_methods()) == ["only_here"]
        assert second._daffi_methods() == {}

    def test_async_def_allowed(self, base):
        # A sync Service accepts it too and answers each call with an error
        # that names AsyncService.
        async def my_async_fn():
            pass

        assert "my_async_fn" in base("x", callbacks=[my_async_fn])._daffi_methods()

    def test_no_warn_without_annotation(self, base):
        """No warning when there is no return annotation."""
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")

            @base("x").callback
            def fn_no_ann():
                return 42

        assert not any(issubclass(w.category, UserWarning) for w in caught)

    def test_a_running_node_is_told_about_a_new_function(self, base):
        class Node:
            refreshed = 0

            def refresh(self):
                self.refreshed += 1

        service = base("x")
        service._daffi_node = node = Node()

        @service.callback
        def later():
            pass

        assert node.refreshed == 1

    # ── error cases ───────────────────────────────────────────────────────────

    def test_duplicate_name_raises_and_keeps_the_first(self, base):
        service = base("x")

        @service.callback
        def fn_dup() -> int:
            return 1

        def second() -> int:
            return 2

        second.__name__ = "fn_dup"
        with pytest.raises(InitializationError, match="already offers 'fn_dup'"):
            service.callback(second)
        assert service._daffi_methods()["fn_dup"]() == 1

    def test_duplicate_in_callbacks_raises(self, base):
        def fn_dup():
            pass

        with pytest.raises(InitializationError, match="already offers 'fn_dup'"):
            base("x", callbacks=[fn_dup, fn_dup])

    def test_function_named_like_a_method_raises(self, base):
        class Calc(base):
            def add(self, a, b):
                return a + b

        def add(a, b):
            return 0

        service = Calc()
        with pytest.raises(InitializationError, match="already offers 'add'"):
            service.callback(add)
        assert service._daffi_methods()["add"](1, 2) == 3

    def test_lambda_raises(self, base):
        with pytest.raises(InitializationError, match="lambda"):
            base("x").callback(lambda x: x)

    def test_class_raises_and_points_to_inheritance(self, base):
        class Ops:
            def add(self, a, b):
                return a + b

        with pytest.raises(InitializationError, match=f"inherit from {base.__name__}$"):
            base("x").callback(Ops)

    @pytest.mark.parametrize("value", [len, 5, None, "name", object()])
    def test_other_objects_raise(self, base, value):
        with pytest.raises(InitializationError, match="is not a function"):
            base("x").callback(value)

    def test_generator_function_raises(self, base):
        def my_gen():
            yield 1

        with pytest.raises(InitializationError, match="generator"):
            base("x").callback(my_gen)

    def test_async_generator_raises(self, base):
        async def my_agen():
            yield 1

        with pytest.raises(InitializationError, match="generator"):
            base("x").callback(my_agen)

    def test_private_function_raises(self, base):
        def _secret():
            pass

        service = base("x")
        with pytest.raises(InitializationError, match="'_secret' is private"):
            service.callback(_secret)
        assert service._daffi_methods() == {}

    @pytest.mark.parametrize("callbacks", ["add", b"add", 5, len])
    def test_callbacks_must_be_a_collection(self, base, callbacks):
        with pytest.raises(InitializationError, match="collection of functions"):
            base("x", callbacks=callbacks)


# ══════════════════════════════════════════════════════════════════════════════
# Methods of a subclass
# ══════════════════════════════════════════════════════════════════════════════


class TestSubclass:
    """A subclass offers its public methods."""

    def test_offers_all_public_methods_bound_to_the_instance(self, base):
        class MyOps(base):
            def __init__(self, factor):
                self._factor = factor

            def mul(self, a: int) -> int:
                return a * self._factor

            async def amul(self, a: int) -> int:
                return a * self._factor

        methods = MyOps(3)._daffi_methods()
        assert sorted(methods) == ["amul", "mul"]
        assert methods["mul"](5) == 15
        assert MyOps(4)._daffi_methods()["mul"](5) == 20

    def test_the_library_class_offers_nothing(self, base):
        assert base("x")._daffi_methods() == {}

    def test_skips_private_methods(self, base):
        class MyPrivate(base):
            def public_fn(self):
                pass

            def _private_fn(self):
                pass

            def __mangled(self):
                pass

            def __call__(self):
                pass

        assert list(MyPrivate()._daffi_methods()) == ["public_fn"]

    def test_static_methods_are_offered(self, base):
        class WithStatic(base):
            @staticmethod
            def double(x):
                return x * 2

        assert WithStatic()._daffi_methods()["double"](4) == 8

    def test_class_methods_are_not_offered(self, base):
        class WithClassMethod(base):
            @classmethod
            def create(cls):
                return cls()

            def visible(self):
                pass

        assert list(WithClassMethod()._daffi_methods()) == ["visible"]

    def test_other_attributes_are_not_offered(self, base):
        class Handler:
            def __call__(self):
                pass

        class WithAttributes(base):
            limit = 5
            handler = Handler()
            builtin = len

            class Config:
                pass

            @property
            def size(self):
                raise AssertionError("listing the methods read a property")

            def visible(self):
                pass

        assert list(WithAttributes()._daffi_methods()) == ["visible"]

    def test_names_of_the_library_class_are_not_offered(self, base):
        class Overrides(base):
            def join(self):
                pass

            def stop(self):
                pass

            def callback(self, func):
                pass

            def visible(self):
                pass

        assert list(Overrides()._daffi_methods()) == ["visible"]

    def test_functions_come_on_top_of_the_methods(self, base):
        class Calc(base):
            def add(self, a, b):
                return a + b

        def sub(a, b):
            return a - b

        service = Calc(callbacks=[sub])
        assert list(service._daffi_methods()) == ["add", "sub"]

    @pytest.mark.parametrize("kind", ["lambda", "generator"])
    def test_unusable_public_methods_raise(self, base, kind):
        def numbers(self):
            yield 1

        member = numbers if kind == "generator" else lambda self: 1
        cls = type("Broken", (base,), {"numbers": member})
        with pytest.raises(InitializationError, match=f"'numbers' is a {kind}"):
            cls()._daffi_methods()


class TestInheritance:
    def test_inherited_methods_are_offered(self, base):
        class Parent(base):
            def from_parent(self):
                return "parent"

        class Child(Parent):
            def from_child(self):
                return "child"

        assert sorted(Child()._daffi_methods()) == ["from_child", "from_parent"]
        assert list(Parent()._daffi_methods()) == ["from_parent"]

    def test_the_override_is_what_runs(self, base):
        class Parent(base):
            def who(self):
                return "parent"

        class Child(Parent):
            def who(self):
                return "child of " + super().who()

        assert Child()._daffi_methods()["who"]() == "child of parent"

    @pytest.mark.parametrize("mixin_first", [True, False])
    def test_mixins_are_offered(self, base, mixin_first):
        class Pings:
            def ping(self):
                return "pong"

        bases = (Pings, base) if mixin_first else (base, Pings)
        cls = type("WithMixin", bases, {})
        assert cls()._daffi_methods()["ping"]() == "pong"

    def test_an_override_with_something_else_takes_it_back(self, base):
        class Parent(base):
            def gone(self):
                pass

            def kept(self):
                pass

        class Child(Parent):
            gone = None

        assert list(Child()._daffi_methods()) == ["kept"]


class TestLocal:
    """``@local`` keeps a public method to this process."""

    def test_sets_local_attribute_bare(self):
        """@local (no parentheses) must set .local = True."""

        @local
        def fn_bare() -> int:
            return 0

        assert fn_bare.local is True

    def test_sets_local_attribute_with_parens(self):
        """@local() (with parentheses) must also work."""

        @local()
        def fn_parens() -> int:
            return 0

        assert fn_parens.local is True

    def test_local_method_is_not_offered_but_callable(self, base):
        class WithLocal(base):
            def visible(self) -> str:
                return "visible"

            @local
            def hidden(self) -> str:
                return "hidden"

        service = WithLocal()
        assert list(service._daffi_methods()) == ["visible"]
        assert service.hidden() == "hidden"

    def test_local_below_staticmethod(self, base):
        class WithLocal(base):
            @staticmethod
            @local
            def hidden():
                return "hidden"

        assert WithLocal()._daffi_methods() == {}
        assert WithLocal.hidden() == "hidden"

    @pytest.mark.parametrize("kind", [staticmethod, classmethod])
    def test_local_above_staticmethod_or_classmethod(self, base, kind):
        class WithLocal(base):
            @local
            @kind
            def hidden(*args):
                return "hidden"

        assert WithLocal()._daffi_methods() == {}
        assert WithLocal.hidden() == "hidden"

    def test_an_override_decides_for_itself(self, base):
        class Parent(base):
            @local
            def opened(self):
                pass

            def closed(self):
                pass

        class Child(Parent):
            def opened(self):
                pass

            @local
            def closed(self):
                pass

        assert list(Parent()._daffi_methods()) == ["closed"]
        assert list(Child()._daffi_methods()) == ["opened"]


# ══════════════════════════════════════════════════════════════════════════════
# service_name
# ══════════════════════════════════════════════════════════════════════════════


class TestServiceName:
    def test_defaults_to_the_class_name(self, base):
        class Users(base):
            pass

        assert Users.service_name == "Users"
        assert Users().service_name == "Users"

    def test_class_attribute(self, base):
        class Users(base):
            service_name = "users"

        assert Users().service_name == "users"

    def test_a_subclass_has_a_name_of_its_own(self, base):
        class Users(base):
            service_name = "users"

        class Admins(Users):
            pass

        assert Admins().service_name == "Admins"

    def test_init_without_super(self, base, hosted):
        class Users(base):
            service_name = "users"

            def __init__(self, db):
                self._db = db

            def get(self, key):
                return self._db[key]

        service = Users({1: "ann"})

        @service.callback
        def count():
            return 1

        hosted.add([service], 1)
        assert sorted(hosted.names()) == ["users.count", "users.get"]
        assert hosted.get("users.get")(1) == "ann"

    def test_super_init_names_each_instance(self, base, hosted):
        class Orders(base):
            service_name = "orders"

            def __init__(self, service_name):
                super().__init__(service_name=service_name)

            def place(self):
                return self.service_name

        hosted.add([Orders("orders-eu"), Orders("orders-us")], 1)
        assert sorted(hosted.names()) == ["orders-eu.place", "orders-us.place"]
        assert hosted.get("orders-us.place")() == "orders-us"
        assert Orders.service_name == "orders"

    def test_a_service_of_functions_needs_a_name(self, base):
        with pytest.raises(InitializationError, match="needs a service_name"):
            base()

    @pytest.mark.parametrize("name", ["", 5, b"users", "a,b"])
    def test_bad_names_raise(self, base, name):
        with pytest.raises(InitializationError, match="service_name"):
            base(name)

    @pytest.mark.parametrize("name", [5, "a,b"])
    def test_bad_class_attribute_is_found_when_the_service_starts(
        self, base, hosted, name
    ):
        """``__init__`` of the subclass need not call ours."""

        class Users(base):
            service_name = name

            def __init__(self):
                pass

        with pytest.raises(InitializationError, match="service_name"):
            hosted.add([Users()], 1)
        assert hosted.services == {}


# ══════════════════════════════════════════════════════════════════════════════
# Hooks
# ══════════════════════════════════════════════════════════════════════════════


class TestHooks:
    """``on_client_connect`` / ``on_client_disconnect``."""

    def test_hooks_are_not_offered(self, base):
        class Watcher(base):
            def on_client_connect(self, name):
                pass

            def on_client_disconnect(self, name):
                pass

            def visible(self):
                pass

        assert list(Watcher()._daffi_methods()) == ["visible"]

    def test_each_hook_gets_its_own_event(self, base, hosted):
        seen = []

        class Watcher(base):
            def on_client_connect(self, name):
                seen.append(("in", name))

            def on_client_disconnect(self, name):
                seen.append(("out", name))

        hosted.add([Watcher()], 1)
        for hook in ("on_client_connect", "on_client_disconnect"):
            for handler in hosted.handlers(hook):
                handler("peer")
        assert seen == [("in", "peer"), ("out", "peer")]

    def test_a_service_without_hooks_has_no_handlers(self, base, hosted):
        hosted.add([base("plain")], 1)
        assert not hosted.handlers("on_client_connect")
        assert not hosted.handlers("on_client_disconnect")

    def test_all_services_and_later_handlers_are_called(self, base, hosted):
        seen = []

        class Watcher(base):
            def on_client_connect(self, name):
                seen.append("hook")

        first, second = Watcher(), base("second")
        hosted.add([first, second], 1)
        handlers = hosted.handlers("on_client_connect")

        def on_first(name):
            seen.append("first")

        # Registered while the node already runs.
        assert first.on_member_added(on_first) is on_first
        second.on_member_added(lambda name: seen.append("second"))
        second.on_member_removed(lambda name: seen.append("removed"))
        assert handlers
        for handler in handlers:
            handler("peer")
        assert seen == ["hook", "first", "second"]


# ══════════════════════════════════════════════════════════════════════════════
# Services on one node
# ══════════════════════════════════════════════════════════════════════════════


def _service(name: str, *methods: str, result=None) -> Service:
    service = Service(name)
    for method in methods:

        def func(*args):
            return result

        func.__name__ = method
        service.callback(func)
    return service


class TestHostedServices:
    def test_methods_go_by_full_name(self, hosted):
        hosted.add(
            [_service("a", "echo", result="a"), _service("b", "echo", result="b")], 1
        )
        assert sorted(hosted.names()) == ["a.echo", "b.echo"]
        assert isinstance(hosted.get("a.echo"), Executor)
        assert (hosted.get("a.echo")(), hosted.get("b.echo")()) == ("a", "b")

    def test_get_missing_returns_none(self, hosted):
        hosted.add([_service("a", "echo")], 1)
        assert hosted.get("echo") is None
        assert hosted.get("a.other") is None

    def test_workers_are_never_shared(self, hosted):
        hosted.add([_service("own-a", "f", "g"), _service("own-b", "f")], 2)
        assert hosted.get("own-a.f").workers is hosted.get("own-a.g").workers
        assert hosted.get("own-a.f").workers is not hosted.get("own-b.f").workers
        assert len(_threads("own-a")) == len(_threads("own-b")) == 2

    def test_duplicate_service_name_raises_and_changes_nothing(self, hosted):
        first = _service("twice", "f", result=1)
        hosted.add([first], 1)
        before = _threads("twice")
        with pytest.raises(InitializationError, match="two services named 'twice'"):
            hosted.add([_service("fresh", "f"), _service("twice", "f")], 1)
        assert hosted.names() == ["twice.f"]
        assert hosted.services == {"twice": first}
        assert _threads("twice") == before
        assert _threads("fresh") == []

    def test_all_or_nothing_when_a_method_is_refused(self, hosted):
        class Broken(Service):
            def numbers(self):
                yield 1

        with pytest.raises(InitializationError, match="generator"):
            hosted.add([_service("good", "f"), Broken()], 1)
        assert hosted.names() == []
        assert hosted.services == {}
        _join_all(_threads("good") + _threads("Broken"))

    def test_remove_ends_the_workers_of_that_service_only(self, hosted):
        leaving, staying = _service("leaving", "f"), _service("staying", "f")
        hosted.add([leaving, staying], 1)
        gone, kept = _threads("leaving"), _threads("staying")
        hosted.remove([leaving])
        assert hosted.names() == ["staying.f"]
        _join_all(gone)
        assert all(thread.is_alive() for thread in kept)

    def test_refresh_picks_up_functions_and_keeps_the_workers(self, hosted):
        service = _service("grows", "f")
        hosted.add([service], 1)
        workers = hosted.get("grows.f").workers

        @service.callback
        def later():
            return "later"

        assert hosted.get("grows.later") is None
        hosted.refresh()
        assert hosted.get("grows.later")() == "later"
        assert hosted.get("grows.later").workers is workers
        assert hosted.get("grows.f").workers is workers

    @pytest.mark.parametrize(
        "group, service",
        [(ServiceGroup, Service), (AsyncServiceGroup, AsyncService)],
    )
    def test_a_group_checks_its_services(self, group, service):
        with pytest.raises(InitializationError, match="at least one"):
            group()
        with pytest.raises(InitializationError, match="duplicate service_name 'x'"):
            group(service("x"), service("x"))
        with pytest.raises(InitializationError, match="expected an instance of"):
            group(service)


# ══════════════════════════════════════════════════════════════════════════════
# Executor
# ══════════════════════════════════════════════════════════════════════════════


class TestExecutor:
    """One method under its full name."""

    def test_call_forwards_arguments(self):
        def fn(a: int, b: int = 10) -> int:
            return a + b

        executor = Executor(fn, "calc.fn", None)
        assert executor(2, 3) == 5
        assert executor(1, b=99) == 100

    def test_bound_method(self):
        class Doubler:
            def double(self, x: int) -> int:
                return x * 2

        assert Executor(Doubler().double, "calc.double", None)(7) == 14

    def test_name_and_text(self):
        def fn():
            pass

        executor = Executor(fn, "calc.fn", None)
        assert executor.name == "calc.fn"
        assert "calc.fn" in str(executor)
        assert repr(executor) == str(executor)

    def test_knows_coroutine_functions(self):
        class Both:
            def plain(self):
                pass

            async def coro(self):
                pass

        assert Executor(Both().coro, "x.coro", None).is_coroutine is True
        assert Executor(Both().plain, "x.plain", None).is_coroutine is False
