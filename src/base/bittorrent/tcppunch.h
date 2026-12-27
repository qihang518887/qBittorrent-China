// SPDX-License-Identifier: GPL-2.0-or-later
#pragma once

#include <array>
#include <functional>

#include <QHostAddress>
#include <QObject>
#include <QTimer>

namespace BitTorrent
{
    class TcpPunch final : public QObject
    {
    public:
        struct Endpoint
        {
            QHostAddress ip;
            quint16 port = 0;
            QString host {};
            bool automatic = false;
        };
        using Targets = std::array<Endpoint, 3>;
        enum class MappingAction { Ignore, Start, Refresh, Withdraw };
        static MappingAction mappingAction(bool upnp, bool tcp, const QHostAddress &address, int handle,
            int externalPort, int listenPort, const QString &currentAddress, int currentHandle);
        static Targets parse(const QString &text);
        static Targets defaults(unsigned int attempt);
        TcpPunch(QObject *parent, const Targets &targets, const Endpoint &source,
            std::function<bool ()> eligible, std::function<void (int)> apply);
        void check();
        void reset();

    private:
        void probe();
        void resolve(int index);
        void startBinding();
        void heartbeat();

        const Targets m_config;
        Targets m_targets {};
        unsigned int m_attempt = 0;
        const Endpoint m_source;
        const std::function<bool ()> m_eligible;
        const std::function<void (int)> m_apply;
        QTimer m_timer;
        QObject *m_round = nullptr;
        bool m_active = false;
    };
}
