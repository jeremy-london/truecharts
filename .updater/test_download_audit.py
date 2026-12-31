import tempfile
import time
import unittest
from pathlib import Path

from download_audit import classify, scan


class AuditTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.media = self.root / "media"
        self.usenet = self.root / "usenet/completed/Radarr/Film/movie.mkv"
        self.torrent = self.root / "torrents/Album/track.flac"
        self.media.mkdir()
        for p in [self.usenet, self.torrent]:
            p.parent.mkdir(parents=True)
            p.write_bytes(b"example")

    def review(self, clients=(), busy=False, queue=(), history=()):
        return classify(
            scan(self.root, time.time() + 10),
            self.root,
            self.media,
            clients,
            busy,
            queue,
            history,
        )

    def test_recent_and_partial_files_ignored(self):
        self.assertFalse(scan(self.root, time.time() - 30 * 86400))
        for name in [
            "test.!qB",
            "test.part",
            ".DS_Store",
            "temp/test",
            "incomplete/test",
        ]:
            p = self.root / "torrents" / name
            p.parent.mkdir(exist_ok=True)
            p.touch()
        (self.root / "torrents/link").symlink_to(self.usenet)
        self.assertEqual(len(self.review()), 2)

    def test_active_seeding_and_paused_are_protected(self):
        for state in ["downloading", "uploading", "stoppedUP", "checkingUP"]:
            client = {"state": state, "content_path": str(self.torrent.parent)}
            self.assertEqual(self.review([client], busy=True), [])
        self.assertEqual(
            len(self.review(queue=[dict(outputPath=str(self.usenet.parent))])), 1
        )
        self.assertEqual(len(self.review(queue=[dict(title="Film")])), 1)

    def test_import_requires_existing_matching_copy(self):
        dest = self.media / "movie.mkv"
        h = [
            dict(
                eventType="downloadFolderImported",
                data=dict(droppedPath=str(self.usenet), importedPath=str(dest)),
            )
        ]

        def status():
            return next(
                i["status"]
                for i in self.review(history=h)
                if i["path"] == str(self.usenet)
            )

        self.assertIn("not verified", status())
        dest.write_bytes(b"x")
        self.assertIn("not verified", status())
        dest.write_bytes(self.usenet.read_bytes())
        self.assertIn("confirmed", status())
        self.assertEqual(self.usenet.read_bytes(), b"example")
