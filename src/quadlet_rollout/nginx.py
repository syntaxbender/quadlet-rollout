import http.client
import os
import re
import secrets
import shutil
import time
from dataclasses import dataclass
from ipaddress import IPv4Address
from pathlib import Path, PurePosixPath

from .commands import run
from .git import SHA, Repository
from .models import DeployError, DeployState
from .state import atomic_write, save

DNS_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
DOMAIN = re.compile(rf"(?:{DNS_LABEL}\.)+{DNS_LABEL}")
CERT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
CONF_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.conf")
KEYS = {"CERT_NAME", "CERT_EMAIL", "DOMAINS"}


@dataclass(frozen=True)
class Certificate:
    name: str
    email: str
    domains: frozenset[str]


def certificate_definitions(files: dict[PurePosixPath, bytes]) -> dict[str, Certificate]:
    bundles = {}
    for path, data in sorted(files.items()):
        if path.parts[0] != "cert-bundles" or path.suffix != ".env":
            continue
        fields = {}
        for line in data.decode().splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            key, sep, value = line.partition("=")
            key, value = key.strip(), value.strip()
            if not sep or key not in KEYS or key in fields:
                raise DeployError("invalid_certificate_definition", f"Invalid or repeated field in {path}")
            if len(value) >= 2 and value[0] in ("'", '"') and value[-1] == value[0]:
                value = value[1:-1]
            fields[key] = value
        name, email = fields.get("CERT_NAME", ""), fields.get("CERT_EMAIL", "")
        domains = frozenset(fields.get("DOMAINS", "").lower().replace(",", " ").split())
        if not CERT_NAME.fullmatch(name) or not re.fullmatch(r"[^@\s]+@[^@\s]+", email):
            raise DeployError(
                "invalid_certificate_definition", f"Invalid certificate name or email in {path}"
            )
        if not domains or any(len(d) > 253 or not DOMAIN.fullmatch(d) for d in domains):
            raise DeployError("invalid_certificate_domains", f"Invalid domain list in {path}")
        if name in bundles:
            raise DeployError("duplicate_certificate", f"Repeated certificate name {name}")
        bundles[name] = Certificate(name, email, domains)
    return bundles


def site_files(files: dict[PurePosixPath, bytes]) -> dict[str, bytes]:
    sites = {}
    for path, data in sorted(files.items()):
        context = path.parts[0]
        if context not in {"http", "https", "stream"} or path.suffix != ".conf":
            continue
        if len(path.parts) != 2 or not CONF_NAME.fullmatch(path.name):
            raise DeployError("invalid_nginx_path", f"Expected a .conf file directly under nginx/{context}")
        name = f"stream/{path.name}" if context == "stream" else f"{context}-{path.name}"
        sites[name] = data
    return sites


def certificate_pending(cert: Certificate, live: Path) -> bool:
    fullchain = live / cert.name / "fullchain.pem"
    private_key = live / cert.name / "privkey.pem"
    if not fullchain.exists():
        return True
    domains = run(["openssl", "x509", "-in", str(fullchain), "-noout", "-ext", "subjectAltName"])
    covered = {domain.lower() for domain in re.findall(r"DNS:([^,\s]+)", domains.stdout.decode())}
    if covered - cert.domains:
        raise DeployError(
            "certificate_shrink_requires_new_name", f"Use a new CERT_NAME to reduce the scope of {cert.name}"
        )
    valid = run(["openssl", "x509", "-in", str(fullchain), "-noout", "-checkend", "0"], allowed=(0, 1))
    return valid.returncode != 0 or covered != cert.domains or not private_key.exists()


def test_nginx(stream_include: Path | None = None) -> None:
    try:
        result = run(["nginx", "-T" if stream_include else "-t"])
    except DeployError as error:
        raise DeployError("nginx_validation_failed", str(error)) from error
    include_header = f"# configuration file {stream_include}:".encode()
    if stream_include and include_header not in result.stdout.splitlines():
        raise DeployError(
            "nginx_stream_include_missing",
            f"Nginx must include {stream_include.parent}/*.conf inside its stream block.",
        )


def reload_nginx() -> None:
    try:
        run(["systemctl", "reload", "nginx.service"])
    except DeployError as error:
        raise DeployError("nginx_reload_failed", str(error)) from error


def dns_listening(address: str) -> bool:
    sockets = run(["ss", "-H", "-lnutp", "sport = :53"], timeout=5).stdout.decode()
    protocols = set()
    for line in sockets.splitlines():
        fields = line.split()
        if len(fields) >= 5 and fields[4] == f"{address}:53" and '"nginx"' in line:
            protocols.add(fields[0])
    return {"tcp", "udp"} <= protocols


def deploy_dns(directory: Path, files: dict[PurePosixPath, bytes], address: str | None) -> bool:
    """Apply the optional DNS listener independently of HTTP certificate issuance."""
    path = directory / "quadlet-rollout-acme-dns.conf"
    previous = path.read_bytes() if path.exists() else None
    desired = None
    if address:
        ip = IPv4Address(address)
        if ip.is_unspecified or ip.is_multicast:
            raise DeployError("invalid_dns_address", "Specify a single host IPv4 address")
        if not directory.is_dir():
            raise DeployError("nginx_stream_include_missing", f"Missing stream directory: {directory}")
        template = files.get(PurePosixPath("stream/acme-dns.conf.tmpl"))
        if not template or b"@ACME_DNS_LISTEN_IP@" not in template:
            raise DeployError("missing_dns_template", "Expected nginx/stream/acme-dns.conf.tmpl")
        desired = template.replace(b"@ACME_DNS_LISTEN_IP@", str(ip).encode())
    if previous == desired and (not address or dns_listening(address)):
        return False

    def activate(content: bytes | None) -> None:
        if content is None:
            path.unlink(missing_ok=True)
            test_nginx()
        else:
            atomic_write(path, content)
            test_nginx(path)
        reload_nginx()

    try:
        activate(desired)
        # A successful reload command only means that the master received the signal.
        if address:
            for _ in range(20):
                if dns_listening(address):
                    break
                time.sleep(0.25)
            else:
                raise DeployError("dns_bind_failed", f"Nginx did not bind TCP and UDP on {address}:53")
    except (DeployError, OSError):
        activate(previous)
        raise
    return True


def challenge_served(domain: str, filename: str, content: bytes) -> bool:
    connection = http.client.HTTPConnection("127.0.0.1", 80, timeout=3)
    try:
        connection.request("GET", f"/.well-known/acme-challenge/{filename}", headers={"Host": domain})
        result = connection.getresponse()
        return result.status == 200 and result.read(len(content) + 1) == content
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def challenge_config(domains: set[str], webroot: Path) -> bytes:
    return (
        "server {\n"
        "    listen 80;\n"
        "    listen [::]:80;\n"
        f"    server_name {' '.join(sorted(domains))};\n"
        "    location ^~ /.well-known/acme-challenge/ {\n"
        f"        root {webroot};\n"
        "        try_files $uri =404;\n"
        "    }\n"
        "    location / { return 404; }\n"
        "}\n"
    ).encode()


def issue(cert: Certificate, webroot: Path) -> None:
    args = [
        "certbot",
        "certonly",
        "--webroot",
        "-w",
        str(webroot),
        "--cert-name",
        cert.name,
        "--email",
        cert.email,
        "--agree-tos",
        "--non-interactive",
        "--keep-until-expiring",
        "--no-directory-hooks",
    ]
    for domain in sorted(cert.domains):
        args.extend(("-d", domain))
    try:
        run(args, timeout=240)
    except DeployError as error:
        raise DeployError("certificate_issue_failed", str(error)) from error


class Sites:
    def __init__(
        self,
        releases: Path = Path("/etc/nginx/quadlet-rollout/releases"),
        enabled: Path = Path("/etc/nginx/sites-enabled"),
        webroot: Path = Path("/var/www/certbot"),
        live: Path = Path("/etc/letsencrypt/live"),
        stream_enabled: Path = Path("/etc/nginx/stream-conf.d"),
    ):
        self.releases = releases
        self.active = enabled / "quadlet-rollout-managed.conf"
        self.stream_active = stream_enabled / "quadlet-rollout-managed.conf"
        self.challenge = enabled / "quadlet-rollout-acme.conf"
        self.webroot = webroot
        self.live = live

    def include(self, revision: str | None, *, stream: bool = False) -> bytes | None:
        if revision is None:
            return None
        if not SHA.fullmatch(revision):
            raise DeployError("invalid_release", "Invalid Nginx release name")
        directory = self.releases / revision
        if stream:
            directory = directory / "stream"
            if not directory.is_dir():
                return None
        return f"include {directory}/*.conf;\n".encode()

    def includes(self, revision: str | None) -> dict[Path, bytes | None]:
        return {self.active: self.include(revision), self.stream_active: self.include(revision, stream=True)}

    def write_active(self, revision: str | None) -> None:
        for path, content in self.includes(revision).items():
            if content is None:
                path.unlink(missing_ok=True)
            else:
                atomic_write(path, content)

    def validate(self) -> None:
        if self.stream_active.is_file():
            test_nginx(self.stream_active)
        else:
            test_nginx()

    def recover(self, revision: str | None) -> None:
        expected = self.includes(revision)
        if self.challenge.exists() or any(
            (path.read_bytes() if path.exists() else None) != content for path, content in expected.items()
        ):
            self.challenge.unlink(missing_ok=True)
            self.write_active(revision)
            self.validate()
            reload_nginx()

    def prepare(self, revision: str, files: dict[str, bytes]) -> None:
        directory = self.releases / revision
        directory.mkdir(parents=True, exist_ok=True)
        for name, data in files.items():
            destination = directory / name
            destination.parent.mkdir(exist_ok=True)
            atomic_write(destination, data)

    def make_probe(self) -> tuple[Path, bytes]:
        directory = self.webroot / ".well-known/acme-challenge"
        directory.mkdir(parents=True, exist_ok=True, mode=0o755)
        nonce = secrets.token_hex(16)
        probe = directory / f"quadlet-rollout-{nonce}"
        value = nonce.encode()
        atomic_write(probe, value)
        return probe, value

    def issue_needed(self, bundles: dict[str, Certificate]) -> bool:
        pending = [cert for cert in bundles.values() if certificate_pending(cert, self.live)]
        if not pending:
            return False
        domains = set().union(*(cert.domains for cert in pending))
        probe, value = self.make_probe()
        try:
            missing = {domain for domain in domains if not challenge_served(domain, probe.name, value)}
            if missing:
                atomic_write(self.challenge, challenge_config(missing, self.webroot))
                test_nginx()
                reload_nginx()
                self.verify_acme(missing, probe, value)
            for cert in pending:
                issue(cert, self.webroot)
                if certificate_pending(cert, self.live):
                    raise DeployError("certificate_not_ready", f"Invalid issued certificate: {cert.name}")
        finally:
            probe.unlink(missing_ok=True)
            if self.challenge.exists():
                self.challenge.unlink()
                test_nginx()
                reload_nginx()
        return True

    def verify_acme(self, domains: set[str], probe: Path, value: bytes) -> None:
        missing = sorted(domain for domain in domains if not challenge_served(domain, probe.name, value))
        if missing:
            raise DeployError(
                "http_challenge_unavailable", f"ACME HTTP challenge failed for {', '.join(missing)}"
            )

    def activate(self, revision: str, previous: str | None, bundles: dict[str, Certificate]) -> None:
        if self.include(revision, stream=True) and not self.stream_active.parent.is_dir():
            raise DeployError(
                "nginx_stream_include_missing",
                f"Nginx must include {self.stream_active.parent}/*.conf inside its stream block.",
            )
        try:
            self.write_active(revision)
            self.validate()
            reload_nginx()
            if bundles:
                probe, value = self.make_probe()
                try:
                    self.verify_acme(set().union(*(c.domains for c in bundles.values())), probe, value)
                finally:
                    probe.unlink(missing_ok=True)
        except (DeployError, OSError):
            self.write_active(previous)
            self.validate()
            reload_nginx()
            raise

    def prune(self, current: str, previous: str | None) -> None:
        for directory in self.releases.iterdir():
            if directory.name not in {current, previous} and SHA.fullmatch(directory.name):
                shutil.rmtree(directory)


def apply(
    repo: Repository, revision: str, state: DeployState, state_file: Path, *, sites: Sites | None = None
) -> bool:
    sites = sites or Sites()
    files = repo.tree(revision, "nginx/")
    previous_files = repo.tree(state.applied_sha, "nginx/") if state.applied_sha else {}
    sites.recover(state.nginx_release)
    address = os.getenv("ACME_DNS_LISTEN_IP")
    if address:
        state.phase = "dns"
        save(state_file, state)
    dns_changed = deploy_dns(sites.stream_active.parent, files, address)
    state.phase = "plan"
    desired_sites, previous_sites = site_files(files), site_files(previous_files)
    if sites.include(state.nginx_release, stream=True) is None:
        previous_sites = {
            name: data for name, data in previous_sites.items() if not name.startswith("stream/")
        }
    bundles, previous_bundles = certificate_definitions(files), certificate_definitions(previous_files)
    if desired_sites == previous_sites and bundles == previous_bundles:
        return dns_changed

    state.phase = "certificates"
    save(state_file, state)
    issued = sites.issue_needed(bundles)
    if desired_sites == previous_sites and not issued:
        return dns_changed
    sites.prepare(revision, desired_sites)
    state.phase = "validate"
    save(state_file, state)
    previous = state.nginx_release
    sites.activate(revision, previous, bundles)
    sites.prune(revision, previous)
    state.nginx_release = revision
    return True
