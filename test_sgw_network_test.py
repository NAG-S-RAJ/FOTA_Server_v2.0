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

from dnslib import DNSRecord, RCODE
from dnslib.server import DNSLogger, DNSServer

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

    def test_dns_answer_ip_is_configurable(self):
        args = diagnostic.parser().parse_args([
            "--hostname", "testota.globalfota.fcagsdp.com", "--answer-ip", "10.189.126.7"
        ])
        self.assertEqual(args.answer_ip, "10.189.126.7")
        self.assertEqual(args.local_ip, "192.168.4.35")

    def test_sample_dns_response_over_udp(self):
        resolver = diagnostic.SampleDNSResolver({"testota.globalfota.fcagsdp.com": "10.189.126.7"}, 60)
        server = DNSServer(resolver, address="127.0.0.1", port=0,
                           logger=DNSLogger("error", prefix=False))
        server.start_thread()
        try:
            query = DNSRecord.question("testota.globalfota.fcagsdp.com", "A")
            query.header.id = 0x9f2b
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
                client.bind(("127.0.0.1", 0))
                client.settimeout(3)
                client.sendto(query.pack(), server.server.server_address)
                packet, source = client.recvfrom(4096)
            response = DNSRecord.parse(packet)
            self.assertEqual(source, server.server.server_address)
            self.assertEqual(response.header.id, 0x9f2b)
            self.assertEqual(response.header.bitmap, 0x8180)
            self.assertEqual(response.header.rcode, RCODE.NOERROR)
            self.assertEqual(str(response.rr[0].rdata), "10.189.126.7")
            self.assertEqual(response.rr[0].ttl, 60)
        finally:
            server.stop()
            server.server.server_close()

    def test_sample_dns_refuses_other_hostnames(self):
        resolver = diagnostic.SampleDNSResolver({"testota.globalfota.fcagsdp.com": "10.189.126.7"}, 0)
        response = resolver.resolve(DNSRecord.question("other.example", "A"), None)
        self.assertEqual(response.header.rcode, RCODE.REFUSED)
        self.assertEqual(response.rr, [])

    def test_sample_dns_distinct_answers(self):
        resolver = diagnostic.SampleDNSResolver({
            "certmanager.stage.nafta.fcagsdp.com": "192.168.4.35",
            "testota.globalfota.fcagsdp.com": "10.189.126.7",
        }, 0)
        for hostname, address in resolver.records.items():
            response = resolver.resolve(DNSRecord.question(hostname, "A"), None)
            self.assertEqual(str(response.rr[0].rdata), address)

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