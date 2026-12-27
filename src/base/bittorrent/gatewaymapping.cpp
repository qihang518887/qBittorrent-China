// SPDX-License-Identifier: GPL-2.0-or-later
#include "gatewaymapping.h"

#include <utility>

#include <QNetworkAccessManager>
#include <QNetworkDatagram>
#include <QNetworkProxy>
#include <QNetworkReply>
#include <QTimer>
#include <QUdpSocket>
#include <QXmlStreamReader>

namespace
{
    constexpr QStringView Soap = u"http://schemas.xmlsoap.org/soap/envelope/";
    constexpr int MaxReply = 16384;

    bool supported(const QByteArray &service)
    {
        return (service == "urn:schemas-upnp-org:service:WANIPConnection:1")
            || (service == "urn:schemas-upnp-org:service:WANIPConnection:2")
            || (service == "urn:schemas-upnp-org:service:WANPPPConnection:1");
    }

    bool sameGateway(const QUrl &url, const QUrl &description)
    {
        return url.isValid() && (url.scheme() == u"http") && url.userInfo().isEmpty()
            && !url.hasFragment() && (url.host() == description.host()) && (url.port(80) > 0);
    }
}

BitTorrent::GatewayMapping::Control BitTorrent::GatewayMapping::findControl(const QByteArray &xml, const QUrl &description)
{
    if ((xml.size() > 256 * 1024) || !sameGateway(description, description)
        || (QHostAddress(description.host()).protocol() != QAbstractSocket::IPv4Protocol))
        return {};

    QXmlStreamReader reader(xml);
    QUrl base = description;
    Control result;
    while (!reader.atEnd())
    {
        if (reader.readNext() == QXmlStreamReader::DTD)
            return {};
        if (!reader.isStartElement())
            continue;
        if (reader.name() == u"URLBase")
        {
            base = QUrl(reader.readElementText().trimmed(), QUrl::StrictMode);
            if (!sameGateway(base, description))
                return {};
        }
        else if (reader.name() == u"service")
        {
            QByteArray service;
            QString path;
            while (reader.readNextStartElement())
            {
                if (reader.name() == u"serviceType")
                    service = reader.readElementText().trimmed().toLatin1();
                else if (reader.name() == u"controlURL")
                    path = reader.readElementText().trimmed();
                else
                    reader.skipCurrentElement();
            }
            if (!supported(service) || path.isEmpty())
                continue;
            const auto url = base.resolved(QUrl(path, QUrl::StrictMode));
            if (!sameGateway(url, description) || (!result.url.isEmpty() && (result.url != url)))
                return {};
            result = {url, service};
        }
    }
    return reader.hasError() ? Control {} : result;
}

bool BitTorrent::GatewayMapping::matches(const QByteArray &xml, const QHostAddress &client, const quint16 port, const QByteArray &service)
{
    if (!port || !supported(service) || (client.protocol() != QAbstractSocket::IPv4Protocol) || (xml.size() > MaxReply))
        return false;

    QXmlStreamReader reader(xml);
    int depth = 0;
    bool body = false;
    bool response = false;
    bool address = false;
    bool internal = false;
    bool enabled = false;
    while (!reader.atEnd())
    {
        const auto token = reader.readNext();
        if (token == QXmlStreamReader::DTD)
            return false;
        if (token == QXmlStreamReader::EndElement)
            --depth;
        if (token != QXmlStreamReader::StartElement)
            continue;

        const auto name = reader.name();
        switch (++depth)
        {
        case 1:
            if ((name != u"Envelope") || (reader.namespaceUri() != Soap))
                return false;
            break;
        case 2:
            if (body || (name != u"Body") || (reader.namespaceUri() != Soap))
                return false;
            body = true;
            break;
        case 3:
            if (response || (name != u"GetSpecificPortMappingEntryResponse") || (reader.namespaceUri() != QLatin1StringView(service)))
                return false;
            response = true;
            break;
        case 4:
        {
            const auto field = name.toString();
            const auto value = reader.readElementText().trimmed();
            --depth;
            if (field == u"NewInternalClient")
            {
                if (address || (value != client.toString()))
                    return false;
                address = true;
            }
            else if (field == u"NewInternalPort")
            {
                if (internal || (value.toUShort() != port))
                    return false;
                internal = true;
            }
            else if (field == u"NewEnabled")
            {
                if (enabled || ((value != u"1") && (value != u"true")))
                    return false;
                enabled = true;
            }
            break;
        }
        default:
            return false;
        }
    }
    return !reader.hasError() && address && internal && enabled;
}

static void lookup(QNetworkAccessManager *manager, const BitTorrent::GatewayMapping::Control &control, const quint16 listenPort,
    std::function<void (bool)> done)
{
    QNetworkRequest request {control.url};
    request.setAttribute(QNetworkRequest::RedirectPolicyAttribute, QNetworkRequest::ManualRedirectPolicy);
    request.setRawHeader("Content-Type", "text/xml; charset=utf-8");
    request.setRawHeader("SOAPAction", QByteArray("\"") + control.service + "#GetSpecificPortMappingEntry\"");
    const QByteArray payload = QByteArray("<s:Envelope xmlns:s=\"http://schemas.xmlsoap.org/soap/envelope/\"><s:Body>"
        "<u:GetSpecificPortMappingEntry xmlns:u=\"") + control.service + "\"><NewRemoteHost/><NewExternalPort>"
        + QByteArray::number(listenPort) + "</NewExternalPort><NewProtocol>TCP</NewProtocol>"
        "</u:GetSpecificPortMappingEntry></s:Body></s:Envelope>";
    auto *reply = manager->post(request, payload);
    reply->setReadBufferSize(MaxReply + 1);
    QTimer::singleShot(3000, reply, &QNetworkReply::abort);
    QObject::connect(reply, &QNetworkReply::finished, manager, [manager, reply, listenPort, service = control.service, done = std::move(done)]
    {
        manager->deleteLater();
        done((reply->error() == QNetworkReply::NoError)
            && (reply->attribute(QNetworkRequest::HttpStatusCodeAttribute).toInt() == 200)
            && BitTorrent::GatewayMapping::matches(reply->readAll(), QHostAddress::LocalHost, listenPort, service));
    });
}

static void describe(QNetworkAccessManager *manager, const QUrl &description, const quint16 listenPort,
    std::function<void (bool)> done)
{
    QNetworkRequest request {description};
    request.setAttribute(QNetworkRequest::RedirectPolicyAttribute, QNetworkRequest::ManualRedirectPolicy);
    auto *reply = manager->get(request);
    reply->setReadBufferSize(256 * 1024 + 1);
    QTimer::singleShot(3000, reply, &QNetworkReply::abort);
    QObject::connect(reply, &QNetworkReply::finished, manager, [manager, reply, description, listenPort, done = std::move(done)]() mutable
    {
        BitTorrent::GatewayMapping::Control control;
        if ((reply->error() == QNetworkReply::NoError) && (reply->attribute(QNetworkRequest::HttpStatusCodeAttribute).toInt() == 200))
            control = BitTorrent::GatewayMapping::findControl(reply->readAll(), description);
        reply->deleteLater();
        if (control.url.isEmpty())
        {
            manager->deleteLater();
            done(false);
            return;
        }
        lookup(manager, control, listenPort, std::move(done));
    });
}

void BitTorrent::GatewayMapping::queryLoopback(QObject *owner, const quint16 controlPort, const quint16 listenPort,
    std::function<void (bool)> done)
{
    auto *manager = new QNetworkAccessManager(owner);
    manager->setProxy(QNetworkProxy::NoProxy);
    auto *socket = new QUdpSocket(manager);
    socket->setProxy(QNetworkProxy::NoProxy);
    const QHostAddress gateway {QHostAddress::LocalHost};
    const QByteArray search = QByteArray("M-SEARCH * HTTP/1.1\r\nHOST: 127.0.0.1:") + QByteArray::number(controlPort)
        + "\r\nMAN: \"ssdp:discover\"\r\nMX: 1\r\nST: urn:schemas-upnp-org:device:InternetGatewayDevice:1\r\n\r\n";
    if (!socket->bind(gateway, 0) || (socket->writeDatagram(search, gateway, controlPort) != search.size()))
    {
        manager->deleteLater();
        done(false);
        return;
    }
    auto *timeout = new QTimer(socket);
    timeout->setSingleShot(true);
    QObject::connect(timeout, &QTimer::timeout, socket, [manager, socket, done]
    {
        socket->close();
        manager->deleteLater();
        done(false);
    });
    timeout->start(2000);
    QObject::connect(socket, &QUdpSocket::readyRead, socket, [socket, timeout, gateway, controlPort, manager, listenPort, done]
    {
        while (timeout->isActive() && socket->hasPendingDatagrams())
        {
            const auto packet = socket->receiveDatagram(4097);
            if ((packet.senderAddress() != gateway) || (packet.senderPort() != controlPort)
                || (packet.data().size() > 4096) || !packet.data().startsWith("HTTP/1.1 200 OK\r\n"))
                continue;
            for (const auto &line : packet.data().split('\n'))
            {
                if (!line.toLower().startsWith("location:"))
                    continue;
                const auto url = QUrl::fromEncoded(line.mid(9).trimmed(), QUrl::StrictMode);
                if ((url.host() != gateway.toString()) || !sameGateway(url, url))
                    break;
                timeout->stop();
                socket->close();
                describe(manager, url, listenPort, done);
                return;
            }
        }
    });
}
