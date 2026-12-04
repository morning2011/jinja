import hashlib

import pytest

from jinja2 import DictLoader
from jinja2 import Environment
from jinja2.bccache import Bucket
from jinja2.bccache import BytecodeCache
from jinja2.bccache import FileSystemBytecodeCache
from jinja2.bccache import MemcachedBytecodeCache
from jinja2.exceptions import TemplateNotFound


@pytest.fixture
def env(package_loader, tmp_path):
    bytecode_cache = FileSystemBytecodeCache(str(tmp_path))
    return Environment(loader=package_loader, bytecode_cache=bytecode_cache)


class TestByteCodeCache:
    def test_simple(self, env):
        tmpl = env.get_template("test.html")
        assert tmpl.render().strip() == "BAR"
        pytest.raises(TemplateNotFound, env.get_template, "missing.html")

    def test_namespace_isolates_same_template_name(self, tmp_path):
        """Deployments sharing a directory do not reuse each other's
        compilation of a template with the same name."""
        sources = {"index.html": "deployment one"}
        env_one = Environment(
            loader=DictLoader(sources),
            bytecode_cache=FileSystemBytecodeCache(
                str(tmp_path), namespace="deployment-one"
            ),
        )
        assert env_one.get_template("index.html").render() == "deployment one"

        # Same template name, different source, same cache directory.
        sources["index.html"] = "deployment two"
        env_two = Environment(
            loader=DictLoader(sources),
            bytecode_cache=FileSystemBytecodeCache(
                str(tmp_path), namespace="deployment-two"
            ),
        )
        assert env_two.get_template("index.html").render() == "deployment two"

        # Each deployment compiled its own source instead of reusing the
        # cache entry written by the other one.
        files = sorted(p.name for p in tmp_path.iterdir())
        assert len(files) == 2

        # Deployment one still renders its own source from its own entry.
        sources["index.html"] = "deployment one"
        assert env_one.get_template("index.html").render() == "deployment one"

    def test_namespace_recompiles_when_source_changes(self, tmp_path):
        """A source change in one namespace invalidates that namespace's
        entry, and only that one."""
        path = str(tmp_path)
        one = FileSystemBytecodeCache(path, namespace="one")
        two = FileSystemBytecodeCache(path, namespace="two")
        sources = {"index.html": "first"}
        env_one = Environment(loader=DictLoader(sources), bytecode_cache=one)
        env_two = Environment(loader=DictLoader(sources), bytecode_cache=two)
        assert env_one.get_template("index.html").render() == "first"
        assert env_two.get_template("index.html").render() == "first"

        sources["index.html"] = "second"
        assert env_one.get_template("index.html").render() == "second"

        # The other namespace had no entry for the old source to invalidate,
        # so a stale compilation must never leak back into it.
        sources["index.html"] = "first"
        assert env_two.get_template("index.html").render() == "first"

    def test_namespaced_and_legacy_entries_coexist(self, tmp_path):
        """Namespaced caches do not load namespace-less (legacy) entries."""
        legacy = FileSystemBytecodeCache(str(tmp_path))
        legacy_env = Environment(
            loader=DictLoader({"index.html": "legacy"}), bytecode_cache=legacy
        )
        assert legacy_env.get_template("index.html").render() == "legacy"

        namespaced = FileSystemBytecodeCache(str(tmp_path), namespace="new")
        namespaced_env = Environment(
            loader=DictLoader({"index.html": "namespaced"}), bytecode_cache=namespaced
        )
        assert namespaced_env.get_template("index.html").render() == "namespaced"

        # Both entries remain on disk under different keys.
        assert len(list(tmp_path.iterdir())) == 2

    def test_existing_namespaceless_entries_are_still_read(self, tmp_path):
        """Cache files written before namespaces existed keep being used."""
        cache = FileSystemBytecodeCache(str(tmp_path))
        sources = {"index.html": "cached"}
        compile_calls = []

        env = Environment(loader=DictLoader(sources), bytecode_cache=cache)
        original_compile = env.compile
        env.compile = lambda source, name=None, filename=None: (
            compile_calls.append(name) or original_compile(source, name, filename)
        )

        assert env.get_template("index.html").render() == "cached"
        assert compile_calls == ["index.html"]

        # A fresh cache object without a namespace on the same directory
        # loads the previously written entry without recompiling.
        other = Environment(
            loader=DictLoader(sources),
            bytecode_cache=FileSystemBytecodeCache(str(tmp_path)),
        )
        other_compile_calls = []
        original_other_compile = other.compile
        other.compile = lambda source, name=None, filename=None: (
            other_compile_calls.append(name)
            or original_other_compile(source, name, filename)
        )
        assert other.get_template("index.html").render() == "cached"
        assert other_compile_calls == []


class TestBytecodeCacheKey:
    def test_legacy_key_unchanged(self):
        # Keys generated without a namespace must match older versions exactly
        # so old cache files stay valid.
        cache = BytecodeCache()
        expected = hashlib.sha1(b"index.html").hexdigest()
        assert cache.get_cache_key("index.html") == expected
        expected = hashlib.sha1(b"index.html|/tmp/index.html").hexdigest()
        assert cache.get_cache_key("index.html", "/tmp/index.html") == expected

    def test_namespace_changes_key(self):
        assert BytecodeCache().get_cache_key("index.html") != (
            BytecodeCache("a").get_cache_key("index.html")
        )
        assert BytecodeCache("a").get_cache_key("index.html") != (
            BytecodeCache("b").get_cache_key("index.html")
        )
        # Equivalent namespaces still share entries.
        assert BytecodeCache("a").get_cache_key("index.html") == (
            BytecodeCache("a").get_cache_key("index.html")
        )


class MockMemcached:
    class Error(Exception):
        pass

    key = None
    value = None
    timeout = None

    def get(self, key):
        return self.value

    def set(self, key, value, timeout=None):
        self.key = key
        self.value = value
        self.timeout = timeout

    def get_side_effect(self, key):
        raise self.Error()

    def set_side_effect(self, *args):
        raise self.Error()


class TestMemcachedBytecodeCache:
    def test_dump_load(self):
        memcached = MockMemcached()
        m = MemcachedBytecodeCache(memcached)

        b = Bucket(None, "key", "")
        b.code = "code"
        m.dump_bytecode(b)
        assert memcached.key == "jinja2/bytecode/key"

        b = Bucket(None, "key", "")
        m.load_bytecode(b)
        assert b.code == "code"

    def test_namespace_key(self):
        # The namespace is part of the key, so two deployments using the
        # same server and prefix do not overwrite or read each other.
        memcached = MockMemcached()
        one = MemcachedBytecodeCache(memcached, namespace="one")
        two = MemcachedBytecodeCache(memcached, namespace="two")
        bucket = Bucket(None, one.get_cache_key("index.html"), "")
        bucket.code = "code"

        one.dump_bytecode(bucket)
        key_one = memcached.key
        two_bucket = Bucket(None, two.get_cache_key("index.html"), "")
        two_bucket.code = "code"
        two.dump_bytecode(two_bucket)
        key_two = memcached.key

        assert key_one == "jinja2/bytecode/" + one.get_cache_key("index.html")
        assert key_two == "jinja2/bytecode/" + two.get_cache_key("index.html")
        assert key_one != key_two

    def test_exception(self):
        memcached = MockMemcached()
        memcached.get = memcached.get_side_effect
        memcached.set = memcached.set_side_effect
        m = MemcachedBytecodeCache(memcached)
        b = Bucket(None, "key", "")
        b.code = "code"

        m.dump_bytecode(b)
        m.load_bytecode(b)

        m.ignore_memcache_errors = False

        with pytest.raises(MockMemcached.Error):
            m.dump_bytecode(b)

        with pytest.raises(MockMemcached.Error):
            m.load_bytecode(b)
