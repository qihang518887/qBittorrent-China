// SPDX-License-Identifier: GPL-2.0-or-later
#pragma once

#include <functional>

#include <QHostAddress>
#include <QUrl>

namespace BitTorrent::GatewayMapping
{
    struct Control
    {
        QUrl url;
        QByteArray service;
    };

    Control findControl(const QByteArray &xml, const QUrl &description);
    // Check the TCP entry for the requested external port, not just a successful portmap alert.
    bool matches(const QByteArray &xml, const QHostAddress &client, quint16 port,
        const QByteArray &service = "urn:schemas-upnp-org:service:WANIPConnection:1");
    void queryLoopback(QObject *owner, quint16 controlPort, quint16 listenPort, std::function<void (bool)> done);
}
