"""Read-only IGD fixture for the isolated client; never contact an actual gateway."""
import threading
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer

SOAP = 'http://schemas.xmlsoap.org/soap/envelope/'
SERVICE = 'urn:schemas-upnp-org:service:WANIPConnection:1'
ACTION = 'GetSpecificPortMappingEntry'


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        self.server.requests += 1
        length = int(self.headers.get('Content-Length', '0'))
        if (self.path != '/control' or not 0 < length <= 4096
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
    with HTTPServer(('127.0.0.1', 0), Handler) as server:
        server.client = client
        server.valid = server.requests = 0
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join()
