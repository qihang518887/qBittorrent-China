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

    // Observation alone never authorizes an announce. The test verifier is loopback-only.
    class MappedPeerObserver final : public QObject
    {
    public:
        using Eligibility = std::function<bool (const QHostAddress &)>;

        using ApplyPort = std::function<void (int)>;
        MappedPeerObserver(Session *session, const QHostAddress &address, Eligibility eligible, ApplyPort applyPort);

    private:
        void startSample();
        void finishSample();
        void reset();
        void probeLoopback(quint16 source, quint16 server, const std::function<bool ()> &guard);
        void verifyLoopback(quint16 candidate, quint16 source);

        Session *m_session;
        const QHostAddress m_address;
        Eligibility m_eligible;
        ApplyPort m_applyPort;
        QTimer m_timer;
        std::optional<MappedPeerActivity> m_activity;
        std::optional<bool> m_lastActive;
        int m_port = 0;
        int m_pending = 0;
        bool m_probeStarted = false;
        bool m_retryUsed = false;
        bool m_testPortActive = false;
    };
}
