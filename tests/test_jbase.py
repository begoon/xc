from pathlib import Path
import unittest

import xc

DATA = Path(__file__).parent / "data"

# tests/data/sample.j4 and sample.jr hold the same records. They were made
# by the format models in jbc-internals (jfiles/j4.py, jfiles/jr.py), which
# write the same bytes as TAFC.
AM, VM, SM = b"\xfe", b"\xfd", b"\xfc"


def enter(name):
    path = DATA / name
    header = path.read_bytes()[:32]
    probe = xc.JBaseFS()
    assert probe.probe(header, name)
    return probe.enter(header, str(path))


def listing(fs, path):
    return [
        (f.name, f.is_dir(), f.size) for f in xc.sort_files(fs.read_dir(path))
    ]


class JBaseFSTest(unittest.TestCase):
    def check(self, name, label):
        fs = enter(name)
        self.addCleanup(fs.leave)
        self.assertEqual(fs.label, label)

        self.assertEqual(
            listing(fs, ""),
            [
                ("A%2FB%25", True, 5),
                ("BIG", True, 12003),
                ("EMPTY", True, 0),
                ("MULTI", True, 19),
                ("PLAIN", True, 8),
                ("TWELVE", True, 38),
            ],
        )
        self.assertEqual(fs.read_dir("")[0].mod_time, 1800000000.0)

        self.assertEqual(listing(fs, "PLAIN"), [("1", False, 8)])
        self.assertEqual(fs.read_file("PLAIN/1").read(), b"one line")
        self.assertEqual(fs.read_file("A%2FB%25/1").read(), b"slash")
        self.assertEqual(listing(fs, "EMPTY"), [("1", False, 0)])

        # Attributes, values and subvalues
        self.assertEqual(
            listing(fs, "MULTI"),
            [("2", True, 8), ("3", True, 5), ("1", False, 4)],
        )
        self.assertEqual(
            listing(fs, "MULTI/2"),
            [("2", True, 5), ("1", False, 1), ("3", False, 0)],
        )
        self.assertEqual(
            listing(fs, "MULTI/2/2"), [("1", False, 2), ("2", False, 2)]
        )
        self.assertEqual(fs.read_file("MULTI/2/2/2").read(), b"b2")
        # Subvalues with no value mark sit under value 1
        self.assertEqual(listing(fs, "MULTI/3"), [("1", True, 5)])
        self.assertEqual(fs.read_file("MULTI/3/1/1").read(), b"s1")

        # Positions are zero padded so that they sort in order
        names = [f[0] for f in listing(fs, "TWELVE")]
        self.assertEqual(names, [f"{n:02}" for n in range(1, 13)])
        self.assertEqual(fs.read_file("TWELVE/12").read(), b"a12")

        # A record body kept out of its group
        self.assertEqual(fs.read_file("BIG/1").read(), b"x" * 9000)
        self.assertEqual(fs.read_file("BIG/2/1").read(), b"y" * 3000)

        for path in ("NONE", "PLAIN/2", "PLAIN/0", "PLAIN/x", "PLAIN/1/1"):
            with self.assertRaises(OSError, msg=path):
                fs.read_dir(path)
        for path in ("PLAIN", "MULTI/2", "PLAIN/2"):
            with self.assertRaises(OSError, msg=path):
                fs.read_file(path)
        with self.assertRaises(OSError):
            fs.write_file("PLAIN/1", None)
        with self.assertRaises(OSError):
            fs.mkdir_all("NEW")

    def test_j4(self):
        self.check("sample.j4", "J4")

    def test_jr(self):
        self.check("sample.jr", "JR")

    def check_tafc(self, name, label):
        """A file made by TAFC, with TAFC's own listing of its records:
        key, length, first byte and last byte, in SELECT order."""
        fs = enter(name)
        self.addCleanup(fs.leave)
        self.assertEqual(fs.label, label)
        expected = [
            line.split(" ")
            for line in (DATA / (name + ".list")).read_text().splitlines()
        ]
        files = fs.read_dir("")
        self.assertEqual([f.name for f in files], [e[0] for e in expected])
        for f, (key, length, first, last) in zip(files, expected):
            self.assertEqual(f.size, int(length))
            self.assertEqual(f.mod_time, 1800000000.0)
            body = fs.read_file(key + "/1").read()
            self.assertEqual(body, bytes([int(first)]) * int(length))
            self.assertEqual(body[-1], int(last))

    def test_j3(self):
        self.check_tafc("threshold.j3", "J3")

    def test_jp(self):
        self.check_tafc("threshold.jp", "JP")

    def test_probe(self):
        probe = xc.JBaseFS()
        self.assertFalse(probe.probe(b"PK\x03\x04", "sample.j4"))
        self.assertFalse(probe.probe(b"", "sample.j4"))

    def test_damaged(self):
        for name in ("sample.j4", "sample.jr", "threshold.j3", "threshold.jp"):
            header = (DATA / name).read_bytes()[:32]
            with self.assertRaises(OSError):
                xc.JBaseFS().enter(header, __file__)

    def test_names(self):
        self.assertEqual(xc.jbase_name(b"A/B%"), "A%2FB%25")
        self.assertEqual(xc.jbase_name(b""), "%")
        self.assertEqual(xc.jbase_name(b".."), "%%2E%2E")
        self.assertEqual(xc.jbase_name(b"a\x01b"), "a%01b")
        self.assertEqual(xc.jbase_name(b"\xe9"), "\xe9")


if __name__ == "__main__":
    unittest.main()
