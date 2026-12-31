import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from sshtik import connection
from sshtik.connection import choose_keys, resolve_ssh_config


class AgentKey:
    def __init__(self, blob):
        self.blob = blob

    def asbytes(self):
        return self.blob


@unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen")
class TestChooseKeys(unittest.TestCase):
    """The agent key matching IdentityFile goes first, whatever order they were loaded in."""
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.dir = tmp.name
        for name in ("old", "right", "other"):
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "secret", "-C", name, "-f", cls.path(name)], check=True)
        cls.blob = {n: connection._public_blob(cls.path(n)) for n in ("old", "right", "other")}

    @classmethod
    def path(cls, name):
        return os.path.join(cls.dir, name)

    def choose(self, files, loaded, **kw):
        keys = [AgentKey(self.blob[n]) for n in loaded]
        with mock.patch("sshtik.connection.paramiko.Agent") as agent:
            agent.return_value.get_keys.return_value = keys
            how = choose_keys(files, **kw)
        if "pkey" in how:
            how["pkey"] = next(n for n, b in self.blob.items() if b == how["pkey"].blob)
        return how

    def test_public_blob_without_a_pub_file(self):
        copy = self.path("nopub")
        shutil.copy(self.path("right"), copy)
        self.assertEqual(connection._public_blob(copy), self.blob["right"])
        self.assertNotEqual(self.blob["right"], self.blob["old"])

    def test_public_blob_of_something_else(self):
        self.assertIsNone(connection._public_blob(self.path("missing")))
        for text in ("", "not a key", "-----BEGIN OPENSSH PRIVATE KEY-----\n!!!\n-----END OPENSSH PRIVATE KEY-----\n",
                     "-----BEGIN RSA PRIVATE KEY-----\nAAAA\n-----END RSA PRIVATE KEY-----\n"):
            with open(self.path("junk"), "w") as f:
                f.write(text)
            self.assertIsNone(connection._public_blob(self.path("junk")), text)

    def test_configured_key_goes_first(self):
        how = self.choose([self.path("right")], ["old", "other", "right"])
        self.assertEqual(how, {"pkey": "right", "allow_agent": True, "look_for_keys": True})

    def test_identities_only_offers_nothing_else(self):
        how = self.choose(self.path("right"), ["old", "right"], identities_only=True)
        self.assertEqual(how, {"pkey": "right", "allow_agent": False, "look_for_keys": False})

    def test_identities_only_and_key_not_loaded(self):
        how = self.choose([self.path("right")], ["old"], identities_only=True)
        self.assertEqual(how, {"allow_agent": False, "look_for_keys": False})

    def test_several_configured_keys_can_all_be_tried(self):
        how = self.choose([self.path("right"), self.path("other")], ["other", "right"], identities_only=True)
        self.assertEqual(how, {"pkey": "right", "allow_agent": True, "look_for_keys": False})

    def test_nothing_configured_or_recognised_is_as_before(self):
        before = {"allow_agent": True, "look_for_keys": True}
        self.assertEqual(self.choose(None, ["old"]), before)
        self.assertEqual(self.choose([self.path("missing")], ["old"], identities_only=True), before)

    def test_no_agent(self):
        with mock.patch("sshtik.connection.paramiko.Agent", side_effect=OSError):
            self.assertEqual(choose_keys([self.path("right")]), {"allow_agent": True, "look_for_keys": True})


class TestIdentitiesOnly(unittest.TestCase):
    def test_read_from_config(self):
        with tempfile.TemporaryDirectory() as home:
            os.mkdir(os.path.join(home, ".ssh"))
            with open(os.path.join(home, ".ssh", "config"), "w") as f:
                f.write("Host a\n  IdentitiesOnly yes\nHost b\n  IdentitiesOnly no\n")
            with mock.patch.dict(os.environ, {"HOME": home}):
                self.assertEqual([resolve_ssh_config(h)["identities_only"] for h in "abc"], [True, False, False])


if __name__ == "__main__":
    unittest.main()
