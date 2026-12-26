// SPDX-License-Identifier: GPL-2.0-or-later
#pragma once

#include <functional>

#include <QHostAddress>

namespace BitTorrent::GatewayMapping
{
    // Check the TCP entry for the requested external port, not just a successful portmap alert.
    bool matches(const QByteArray &xml, const QHostAddress &client, quint16 port);
    void queryLoopback(QObject *owner, quint16 controlPort, quint16 listenPort, std::function<void (bool)> done);
}
