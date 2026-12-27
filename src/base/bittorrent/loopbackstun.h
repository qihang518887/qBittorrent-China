// SPDX-License-Identifier: GPL-2.0-or-later
#pragma once

#include <functional>

#include <QObject>
#include <QTcpSocket>
#include <QTimer>

#include "stunbinding.h"

namespace BitTorrent
{
    // Single use. The Target overload is restricted to the loopback fixtures.
    class LoopbackStun final : public QObject
    {
    public:
        using Result = std::optional<Stun::Mapping>;
        using Guard = std::function<bool ()>;
        using Callback = std::function<void (Result)>;

        LoopbackStun(QObject *parent, Guard guard, Callback callback);
        ~LoopbackStun() override;
        static bool bindSource(QTcpSocket &socket, quint16 port);
        static bool bindSource(QTcpSocket &socket, const QHostAddress &address, quint16 port, bool shared);
        void startBound(const QHostAddress &source, quint16 sourcePort, const QHostAddress &destination,
            quint16 serverPort, int timeoutMs, bool shared);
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
