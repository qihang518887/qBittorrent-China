"""Read-only IGD fixture for the isolated client; never contact an actual gateway."""
import threading
import socketserver
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer

SOAP = 'http://schemas.xmlsoap.org/soap/envelope/'
SERVICE = 'urn:schemas-upnp-org:service:WANIPConnection:1'
ACTION = 'GetSpecificPortMappingEntry'


class Discovery(socketserver.BaseRequestHandler):
    def handle(self):
        request, sock = self.request
        if (not request.startswith(b'M-SEARCH * HTTP/1.1\r\n') or b'MAN: "ssdp:discover"\r\n' not in request
                or b'ST: urn:schemas-upnp-org:device:InternetGatewayDevice:1\r\n' not in request):
            return
        server = self.server.http
        server.searches += 1
        response = (f'HTTP/1.1 200 OK\r\nLocation: http://127.0.0.1:{server.server_port}/igd/{server.searches}.xml\r\n\r\n')
        sock.sendto(response.encode(), self.client_address)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if not self.server.searches or self.path != f'/igd/{self.server.searches}.xml':
            self.send_error(404)
            return
        self.server.descriptions += 1
        body = ('<root xmlns="urn:schemas-upnp-org:device-1-0"><device><serviceList><service>'
                f'<serviceType>{SERVICE}</serviceType><controlURL>../wan/{self.server.descriptions}</controlURL>'
                '</service></serviceList></device></root>').encode()
        self.send_response(200)
        self.send_header('Content-Type', 'text/xml')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        self.server.requests += 1
        length = int(self.headers.get('Content-Length', '0'))
        if (not self.server.descriptions or self.path != f'/wan/{self.server.descriptions}' or not 0 < length <= 4096
                or self.headers.get('SOAPAction') != f'"{SERVICE}#{ACTION}"'):
            self.send_error(400)
            return
        root = ET.fromstring(self.rfile.read(length))
        entry = root.find(f'{{{SOAP}}}Body/{{{SERVICE}}}{ACTION}')
        if (root.tag != f'{{{SOAP}}}Envelope' or entry is None
                or [(field.tag, field.text) for field in entry] != [
                    ('NewRemoteHost', None), ('NewExternalPort', '18080'), ('NewProtocol', 'TCP')]):
            self.send_error(400)
            return
        body = (f'<s:Envelope xmlns:s="{SOAP}"><s:Body><u:{ACTION}Response xmlns:u="{SERVICE}">'
                '<NewInternalPort>18080</NewInternalPort>'
                f'<NewInternalClient>{self.server.client}</NewInternalClient><NewEnabled>1</NewEnabled>'
                '<NewPortMappingDescription>fixture</NewPortMappingDescription><NewLeaseDuration>3600</NewLeaseDuration>'
                f'</u:{ACTION}Response></s:Body></s:Envelope>').encode()
        self.server.valid += 1
        self.send_response(200)
        self.send_header('Content-Type', 'text/xml')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@contextmanager
def gateway(client):
    with HTTPServer(('127.0.0.1', 0), Handler) as server, socketserver.UDPServer(('127.0.0.1', 0), Discovery) as discovery:
        discovery.http = server
        server.discovery_port = discovery.server_address[1]
        server.searches = 0
        server.client = client
        server.valid = server.requests = server.descriptions = 0
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        search = threading.Thread(target=discovery.serve_forever, daemon=True)
        search.start()
        try:
            yield server
        finally:
            discovery.shutdown()
            search.join()
            server.shutdown()
            worker.join()
