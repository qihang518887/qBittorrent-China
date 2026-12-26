// SPDX-License-Identifier: GPL-2.0-or-later
#include "gatewaymapping.h"

#include <utility>

#include <QNetworkAccessManager>
#include <QNetworkProxy>
#include <QNetworkReply>
#include <QTimer>
#include <QXmlStreamReader>

namespace
{
    constexpr auto Service = "urn:schemas-upnp-org:service:WANIPConnection:1";
    constexpr QStringView Soap = u"http://schemas.xmlsoap.org/soap/envelope/";
    constexpr int MaxReply = 16384;
}

bool BitTorrent::GatewayMapping::matches(const QByteArray &xml, const QHostAddress &client, const quint16 port)
{
    if (!port || (client.protocol() != QAbstractSocket::IPv4Protocol) || (xml.size() > MaxReply))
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
            if (response || (name != u"GetSpecificPortMappingEntryResponse") || (reader.namespaceUri() != QLatin1StringView(Service)))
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

void BitTorrent::GatewayMapping::queryLoopback(QObject *owner, const quint16 controlPort, const quint16 listenPort,
    std::function<void (bool)> done)
{
    auto *manager = new QNetworkAccessManager(owner);
    manager->setProxy(QNetworkProxy::NoProxy);
    QNetworkRequest request {QUrl(QStringLiteral("http://127.0.0.1:%1/control").arg(controlPort))};
    request.setAttribute(QNetworkRequest::RedirectPolicyAttribute, QNetworkRequest::ManualRedirectPolicy);
    request.setRawHeader("Content-Type", "text/xml; charset=utf-8");
    request.setRawHeader("SOAPAction", QByteArray("\"") + Service + "#GetSpecificPortMappingEntry\"");
    const QByteArray payload = QByteArray("<s:Envelope xmlns:s=\"http://schemas.xmlsoap.org/soap/envelope/\"><s:Body>"
        "<u:GetSpecificPortMappingEntry xmlns:u=\"") + Service + "\"><NewRemoteHost/><NewExternalPort>"
        + QByteArray::number(listenPort) + "</NewExternalPort><NewProtocol>TCP</NewProtocol>"
        "</u:GetSpecificPortMappingEntry></s:Body></s:Envelope>";
    auto *reply = manager->post(request, payload);
    reply->setReadBufferSize(MaxReply + 1);
    QTimer::singleShot(3000, reply, &QNetworkReply::abort);
    QObject::connect(reply, &QNetworkReply::finished, owner, [manager, reply, listenPort, done = std::move(done)]
    {
        manager->deleteLater();
        done((reply->error() == QNetworkReply::NoError)
            && (reply->attribute(QNetworkRequest::HttpStatusCodeAttribute).toInt() == 200)
            && matches(reply->readAll(), QHostAddress::LocalHost, listenPort));
    });
}
