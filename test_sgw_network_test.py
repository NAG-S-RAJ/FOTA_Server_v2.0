import contextlib
import io
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import sgw_network_test as diagnostic


class DiagnosticTests(unittest.TestCase):
    def test_dns_name_validation(self):
        self.assertEqual(diagnostic.dns_name("Cert.Example.COM."), "cert.example.com")
        for name in ("", "bad/name", "-bad.example", "bad..example", "bad*.example"):
            with self.subTest(name=name), self.assertRaises(Exception):
                diagnostic.dns_name(name)

    def test_probe_connects_to_requested_port(self):
        listener = diagnostic.create_listener("127.0.0.1", 0)
        try:
            with patch.object(diagnostic, "log") as report:
                diagnostic.probe("127.0.0.1", "127.0.0.1", listener.getsockname()[1])
            report.assert_called_once()
            self.assertIn("connected (protocol not tested)", report.call_args.args[0])
        finally:
            listener.close()

    def test_existing_capture_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            capture = Path(directory) / "capture.pcap"
            capture.write_bytes(b"existing")
            with patch.object(diagnostic.os, "name", "posix"), \
                    patch.object(diagnostic.os, "geteuid", return_value=0, create=True), \
                    patch.object(diagnostic.shutil, "which", return_value="available"), \
                    patch.object(diagnostic.subprocess, "Popen") as launch, \
                    contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                diagnostic.main(["--hostname", "cert.example.com", "--capture", str(capture)])
            launch.assert_not_called()
            self.assertEqual(capture.read_bytes(), b"existing")

    def test_dns_uses_exact_host_record(self):
        with tempfile.TemporaryDirectory() as directory:
            capture = Path(directory) / "capture.pcap"
            with patch.object(diagnostic.os, "name", "posix"), \
                    patch.object(diagnostic.os, "geteuid", return_value=0, create=True), \
                    patch.object(diagnostic.shutil, "which", return_value="available"), \
                    patch.object(diagnostic.subprocess, "Popen") as launch, \
                    patch.object(diagnostic.threading, "Event") as event, \
                    patch.object(diagnostic, "log"):
                launch.return_value.poll.return_value = None
                event.return_value.wait.side_effect = [False, True]
                result = diagnostic.main(["--hostname", "cert.example.com", "--capture", str(capture)])
            self.assertEqual(result, 0)
            dns_command = launch.call_args_list[1].args[0]
            self.assertIn("--host-record=cert.example.com,192.168.4.35", dns_command)

    @unittest.skipUnless(shutil.which("openssl"), "openssl is required for loopback TLS")
    def test_tls_receives_fragmented_http_request(self):
        with tempfile.TemporaryDirectory() as directory:
            subprocess.run(
                ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                 "-subj", "/CN=localhost", "-keyout", "key.pem", "-out", "cert.pem"],
                cwd=directory, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(str(Path(directory) / "cert.pem"), str(Path(directory) / "key.pem"))
            listener = diagnostic.create_listener("127.0.0.1", 0)
            stop = threading.Event()
            worker = threading.Thread(target=diagnostic.serve, args=(
                listener, lambda connection, peer: diagnostic.handle_tls(
                    connection, context, peer, "127.0.0.1"), stop))
            worker.start()
            try:
                client_context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                client_context.check_hostname = False
                client_context.verify_mode = ssl.CERT_NONE
                with patch.object(diagnostic, "log") as report:
                    with socket.create_connection(listener.getsockname(), timeout=5) as raw:
                        with client_context.wrap_socket(raw, server_hostname="localhost") as client:
                            client.sendall(b"GET /status?secret=value HTTP/1.1\r\n")
                            client.sendall(b"Host: localhost\r\n\r\n")
                            self.assertIn(b"501 Not Implemented", client.recv(4096))
                    messages = "\n".join(call.args[0] for call in report.call_args_list)
                    self.assertIn("TLS established", messages)
                    self.assertIn("method=GET path=/status", messages)
                    self.assertNotIn("secret=value", messages)
            finally:
                stop.set()
                listener.close()
                worker.join(timeout=2)


if __name__ == "__main__":
    unittest.main()