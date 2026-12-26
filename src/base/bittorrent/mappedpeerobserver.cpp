// SPDX-License-Identifier: GPL-2.0-or-later
#include "mappedpeerobserver.h"

#include <utility>

#include <QFutureWatcher>
#include <QPointer>

#include "base/logger.h"
#include "peerinfo.h"
#include "session.h"
#include "torrent.h"

using namespace BitTorrent;

MappedPeerObserver::MappedPeerObserver(Session *session, const QHostAddress &address, Eligibility eligible)
    : QObject(session)
    , m_session {session}
    , m_address {address}
    , m_eligible {std::move(eligible)}
{
    connect(&m_timer, &QTimer::timeout, this, &MappedPeerObserver::startSample);
    m_timer.start(10000);
}

void MappedPeerObserver::reset()
{
    m_activity.reset();
    m_lastActive.reset();
}

void MappedPeerObserver::startSample()
{
    // Never queue multiple scans. Late results must not count in the next window.
    const int port = m_session->port();
    if (m_pending || (port <= 0) || (port > 65535) || !m_eligible(m_address))
    {
        reset();
        return;
    }
    if (!m_activity || (port != m_port))
    {
        reset();
        m_port = port;
        m_activity.emplace(m_address.toIPv4Address(), static_cast<quint16>(port));
    }

    const auto torrents = m_session->torrents();
    for (Torrent *torrent : torrents)
    {
        if (torrent->isStopped() || !torrent->peersCount())
            continue;

        ++m_pending;
        auto *watcher = new QFutureWatcher<QList<PeerInfo>>(this);
        connect(watcher, &QFutureWatcher<QList<PeerInfo>>::finished, this, [this, watcher, source = QPointer(torrent)]
        {
            watcher->deleteLater();
            if (m_activity && source && !watcher->isCanceled() && watcher->future().resultCount())
            {
                const auto peers = watcher->result();
                for (const PeerInfo &peer : peers)
                    peer.sampleMappedTraffic(*m_activity);
            }
            if (--m_pending == 0)
                finishSample();
        });
        watcher->setFuture(torrent->fetchPeerInfo());
    }
    if (!m_pending)
        finishSample();
}

void MappedPeerObserver::finishSample()
{
    if (!m_activity || (m_session->port() != m_port) || !m_eligible(m_address))
    {
        reset();
        return;
    }

    const bool active = m_activity->finishSample();
    if (m_lastActive != active)
    {
        m_lastActive = active;
        LogMsg(active ? QStringLiteral("[qbt-punch] 指定端点有 IPv4 TCP 入站数据变化（仅观察）")
                      : QStringLiteral("[qbt-punch] 未观测到指定端点的 IPv4 TCP 入站数据变化（仅观察）"), Log::INFO);
    }
}
