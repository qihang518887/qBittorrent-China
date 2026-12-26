// SPDX-License-Identifier: GPL-2.0-or-later
#include "mappedpeerobserver.h"

#include <utility>

#include <QDeadlineTimer>
#include <QFutureWatcher>
#include <QNetworkInterface>
#include <QNetworkProxy>
#include <QPointer>
#include <QTcpSocket>
#include <QUuid>

#include "base/logger.h"
#include "gatewaymapping.h"
#include "loopbackstun.h"
#include "peerinfo.h"
#include "session.h"
#include "torrent.h"

using namespace BitTorrent;

MappedPeerObserver::MappedPeerObserver(Session *session, const QHostAddress &address, Eligibility eligible, ApplyPort applyPort)
    : QObject(session)
    , m_session {session}
    , m_address {address}
    , m_eligible {std::move(eligible)}
    , m_applyPort {std::move(applyPort)}
{
    connect(&m_timer, &QTimer::timeout, this, &MappedPeerObserver::startSample);
    m_timer.start(10000);
}

QString MappedPeerObserver::status() const
{
    if (!m_eligible(m_address))
        return QStringLiteral("restricted");
    if (m_testPortActive)
        return QStringLiteral("verified_loopback");
    if (!m_lastActive || (m_session->port() != m_port))
        return QStringLiteral("waiting");
    return *m_lastActive ? QStringLiteral("inbound_activity") : QStringLiteral("idle");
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

    if (!m_probeStarted && (m_address == QHostAddress::LocalHost) && qEnvironmentVariableIsSet("QBT_CHINA_OBSERVE_IPV4"))
    {
        const auto source = qEnvironmentVariable("QBT_CHINA_TEST_SOURCE_PORT").toUShort();
        const auto server = qEnvironmentVariable("QBT_CHINA_TEST_STUN_PORT").toUShort();
        if (source && server && (server != port) && (source != server))
        {
            m_probeStarted = true;
            probeLoopback(source, server, [this, port] { return (m_session->port() == port) && m_eligible(m_address); });
        }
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

void MappedPeerObserver::probeLoopback(const quint16 source, const quint16 server, const std::function<bool ()> &guard)
{
    const bool dual = qEnvironmentVariableIsSet("QBT_CHINA_TEST_SECOND_STUN_PORT");
    const auto second = qEnvironmentVariable("QBT_CHINA_TEST_SECOND_STUN_PORT").toUShort();
    if (dual && (!second || (second == source) || (second == m_port)))
        return;

    const auto complete = [this, source](const LoopbackStun::Result result)
    {
        LogMsg(result ? QStringLiteral("[qbt-punch] 回环 STUN 已取得候选，未验证入站，未修改汇报")
                      : QStringLiteral("[qbt-punch] 回环 STUN 失败，未修改汇报"), Log::INFO);
        if (!result || (result->ip != 0x7f000001U))
            return;
        if (!qEnvironmentVariableIsSet("QBT_CHINA_TEST_IGD_PORT"))
        {
            verifyLoopback(result->port, source);
            return;
        }
        const auto control = qEnvironmentVariable("QBT_CHINA_TEST_IGD_PORT").toUShort();
        if (!control || (control == m_port) || (control == source) || (m_session->port() != m_port) || !m_eligible(m_address))
            return;
        GatewayMapping::queryLoopback(this, control, static_cast<quint16>(m_port),
            [this, source, result, listener = m_port](const bool matched)
        {
            if (matched && (listener == m_session->port()))
                verifyLoopback(result->port, source);
            else
                LogMsg(QStringLiteral("[qbt-punch] 网关 TCP 转发未确认，保留原汇报"), Log::WARNING);
        });
    };
    auto *probe = new LoopbackStun(this, guard, [this, source, guard, second, complete](const LoopbackStun::Result first)
    {
        if (!second || !first)
        {
            complete(first);
            return;
        }
        // The first socket has been closed. Rebind exactly the same source, never fall back to one sample.
        auto *next = new LoopbackStun(this, guard, [first, complete](const LoopbackStun::Result result)
        {
            if (result && (result != first))
                LogMsg(QStringLiteral("[qbt-punch] 两个 STUN 目标返回不同映射，已停止验证"), Log::WARNING);
            else
                complete(result);
        });
        next->start(source, second, 3000, LoopbackStun::Target::Second);
    });
    probe->start(source, server, 3000, dual ? LoopbackStun::Target::First : LoopbackStun::Target::Local);
}

void MappedPeerObserver::verifyLoopback(const quint16 candidate, const quint16 source)
{
#ifdef Q_OS_LINUX
    // CI helper only: never trust this protocol on a networked host. The verifier
    // must independently reach the listener via the candidate before echoing the ticket.
    const auto verifier = qEnvironmentVariable("QBT_CHINA_TEST_VERIFY_PORT").toUShort();
    const auto allowed = [this, listener = m_port]
    {
        const auto interfaces = QNetworkInterface::allInterfaces();
        return (interfaces.size() == 1) && interfaces.first().flags().testFlag(QNetworkInterface::IsLoopBack)
            && (m_session->port() == listener) && !m_session->announcePort()
            && m_session->announceIP().isEmpty() && m_eligible(m_address);
    };
    if (!verifier || (candidate == m_port) || (verifier == candidate) || !allowed())
        return;

    auto *channel = new QTcpSocket(this);
    channel->setProxy(QNetworkProxy::NoProxy);
    channel->setReadBufferSize(128);
    const QByteArray ticket = QUuid::createUuid().toByteArray(QUuid::Id128) + ' ' + QByteArray::number(candidate) + '\n';
    const bool requireProof = qEnvironmentVariableIsSet("QBT_CHINA_TEST_SECOND_STUN_PORT");
    const QDeadlineTimer expires {15000, Qt::PreciseTimer};
    auto *deadline = new QTimer(channel);
    deadline->setSingleShot(true);
    deadline->setTimerType(Qt::PreciseTimer);
    connect(deadline, &QTimer::timeout, channel, [channel]
    {
        channel->abort();
        channel->deleteLater();
    });
    deadline->start(15000);
    connect(channel, &QTcpSocket::errorOccurred, channel, [channel](const QAbstractSocket::SocketError error)
    {
        // A failed connect does not necessarily emit disconnected().
        if ((error != QAbstractSocket::RemoteHostClosedError) && (channel->state() == QAbstractSocket::UnconnectedState))
            channel->deleteLater();
    });
    connect(channel, &QTcpSocket::connected, this, [this, channel, ticket, allowed, requireProof, expires]
    {
        if (expires.hasExpired() || !allowed())
        {
            channel->abort();
            return;
        }
#ifdef QBT_USES_LIBTORRENT2
        if (requireProof)
            m_inboundProof->arm(ticket.left(32), m_port);
#endif
        if (channel->write(ticket) != ticket.size())
            channel->abort();
    });
    connect(channel, &QTcpSocket::readyRead, this, [this, channel, ticket, candidate, allowed, deadline, source, requireProof, expires]
    {
        if (m_testPortActive || expires.hasExpired())
        {
            channel->abort();
            return;
        }
        if (!channel->canReadLine() && (channel->bytesAvailable() < ticket.size()))
            return;
        bool verified = !requireProof;
#ifdef QBT_USES_LIBTORRENT2
        if (requireProof)
            verified = m_inboundProof->consume();
#endif
        if (!verified || !allowed() || (channel->readAll() != ticket))
        {
            channel->abort();
            return;
        }
        m_testPortActive = true;
        m_applyPort(candidate);
        deadline->start(30000);
        channel->write("applied\n");

        // A successful outbound heartbeat cannot prove that the gateway still forwards to us.
        const auto control = qEnvironmentVariable("QBT_CHINA_TEST_IGD_PORT").toUShort();
        if (control)
        {
            auto *refresh = new QTimer(channel);
            refresh->setTimerType(Qt::PreciseTimer);
            connect(refresh, &QTimer::timeout, channel, [this, channel, control, allowed]
            {
                if (!m_testPortActive || !allowed())
                {
                    channel->abort();
                    return;
                }
                GatewayMapping::queryLoopback(channel, control, static_cast<quint16>(m_port),
                    [channel, allowed](const bool matched)
                {
                    if (!matched || !allowed())
                        channel->abort();
                });
            });
            refresh->start(15000);
        }

        // Idle test only. Never extend the verification deadline based on an outbound reply.
        const auto sink = qEnvironmentVariable("QBT_CHINA_TEST_IDLE_PORT").toUShort();
        if (!sink || (sink == source) || (sink == candidate) || (sink == m_port))
            return;
        auto *timer = new QTimer(channel);
        timer->setTimerType(Qt::PreciseTimer);
        connect(timer, &QTimer::timeout, channel, [this, channel, source, sink, allowed]
        {
            if (!m_testPortActive || !allowed())
            {
                channel->abort();
                return;
            }
            auto *beat = new QTcpSocket(channel);
            beat->setProxy(QNetworkProxy::NoProxy);
            beat->setReadBufferSize(1024);
            connect(beat, &QTcpSocket::connected, beat, [beat, channel, allowed]
            {
                const QByteArray request = QByteArrayLiteral("HEAD / HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n");
                if (!allowed() || (beat->write(request) != request.size()))
                    channel->abort();
            });
            connect(beat, &QTcpSocket::errorOccurred, beat, [channel](const QAbstractSocket::SocketError error)
            {
                if (error != QAbstractSocket::RemoteHostClosedError)
                    channel->abort();
            });
            connect(beat, &QTcpSocket::disconnected, beat, [beat, channel, allowed]
            {
                if (!allowed() || (beat->readAll() != "HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n"))
                    channel->abort();
                beat->deleteLater();
            });
            QTimer::singleShot(3000, beat, [channel] { channel->abort(); });
            if (!LoopbackStun::bindSource(*beat, source))
            {
                channel->abort();
                return;
            }
            beat->connectToHost(QHostAddress::LocalHost, sink);
        });
        timer->start(10000);
    });
    connect(channel, &QTcpSocket::disconnected, this, [this, channel, allowed, source]
    {
#ifdef QBT_USES_LIBTORRENT2
        m_inboundProof->consume();
#endif
        if (std::exchange(m_testPortActive, false))
        {
            m_applyPort(0);
            // One retry only, after a previously verified lease. Never reuse the old ticket.
            if (!m_retryUsed && (qEnvironmentVariableIntValue("QBT_CHINA_TEST_REPROBE") == 1) && allowed())
            {
                m_retryUsed = true;
                const auto server = qEnvironmentVariable("QBT_CHINA_TEST_STUN_PORT").toUShort();
                QTimer::singleShot(10000, this, [this, source, server, allowed]
                {
                    if (allowed())
                        probeLoopback(source, server, allowed);
                });
            }
        }
        channel->deleteLater();
    });
    connect(&m_timer, &QTimer::timeout, channel, [channel, allowed]
    {
        if (!allowed())
            channel->abort();
    });
    channel->connectToHost(QHostAddress::LocalHost, verifier);
#else
    Q_UNUSED(candidate)
    Q_UNUSED(source)
#endif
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
