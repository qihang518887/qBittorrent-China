// SPDX-License-Identifier: GPL-2.0-or-later
#pragma once

#include <functional>
#include <optional>

#include <QHostAddress>
#include <QObject>
#include <QTimer>

#include "mappedpeeractivity.h"

namespace BitTorrent
{
    class Session;

    // Observation never authorizes an announce. The optional probe is loopback-only.
    class MappedPeerObserver final : public QObject
    {
    public:
        using Eligibility = std::function<bool (const QHostAddress &)>;

        MappedPeerObserver(Session *session, const QHostAddress &address, Eligibility eligible);

    private:
        void startSample();
        void finishSample();
        void reset();

        Session *m_session;
        const QHostAddress m_address;
        Eligibility m_eligible;
        QTimer m_timer;
        std::optional<MappedPeerActivity> m_activity;
        std::optional<bool> m_lastActive;
        int m_port = 0;
        int m_pending = 0;
        bool m_probeStarted = false;
    };
}
