// SPDX-License-Identifier: GPL-2.0-or-later
#pragma once

#include <functional>

#include <QObject>
#include <QTcpSocket>
#include <QTimer>

#include "stunbinding.h"

namespace BitTorrent
{
    // Single use. No DNS, no proxy fallback, no externally routable destination.
    class LoopbackStun final : public QObject
    {
    public:
        using Result = std::optional<Stun::Mapping>;
        using Guard = std::function<bool ()>;
        using Callback = std::function<void (Result)>;

        LoopbackStun(QObject *parent, Guard guard, Callback callback);
        ~LoopbackStun() override;
        static bool bindSource(QTcpSocket &socket, quint16 port);
        enum class Target { Local, First, Second };
        void start(quint16 sourcePort, quint16 serverPort, int timeoutMs = 3000, Target target = Target::Local);

    private:
        void finish(Result result);

        Guard m_guard;
        Callback m_callback;
        QTcpSocket m_socket;
        QTimer m_timeout;
        QByteArray m_request;
        QByteArray m_response;
    };
}
