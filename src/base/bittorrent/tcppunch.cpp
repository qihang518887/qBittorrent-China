// SPDX-License-Identifier: GPL-2.0-or-later
#include "tcppunch.h"

#include <utility>

#include <QNetworkProxy>
#include <QStringList>

#include "loopbackstun.h"

using namespace BitTorrent;

TcpPunch::MappingAction TcpPunch::mappingAction(const bool upnp, const bool tcp, const QHostAddress &address,
    const int handle, const int externalPort, const int listenPort, const QString &currentAddress, const int currentHandle)
{
    if (!upnp || !tcp || (handle < 0) || (address.protocol() != QAbstractSocket::IPv4Protocol)
        || !address.toIPv4Address() || (listenPort <= 0))
        return MappingAction::Ignore;
    if (currentAddress.isEmpty())
        return (externalPort == listenPort) ? MappingAction::Start : MappingAction::Ignore;
    if (currentAddress != address.toString())
        return MappingAction::Ignore;
    if (externalPort == listenPort)
        return MappingAction::Refresh;
    return (handle == currentHandle) ? MappingAction::Withdraw : MappingAction::Ignore;
}

TcpPunch::Targets TcpPunch::parse(const QString &text)
{
    Targets targets {};
    const QStringList values = text.simplified().split(u' ');
    if (values.size() != 3)
        return {};
    for (int i = 0; i < 3; ++i)
    {
        const auto parts = values.at(i).split(u':');
        if (parts.size() != 2)
            return {};
        const QHostAddress ip {parts.front()};
        const quint16 port = parts.back().toUShort();
        if (!port || (ip.protocol() != QAbstractSocket::IPv4Protocol) || !ip.toIPv4Address()
            || (ip.toString() != parts.front()) || ip.isMulticast() || (ip == QHostAddress::Broadcast)
            || (i && (ip.isLoopback() != targets[0].ip.isLoopback())))
            return {};
        targets[i] = {ip, port};
    }
    if (targets[0].ip == targets[1].ip)
        return {};
    return targets;
}

TcpPunch::TcpPunch(QObject *parent, const Targets &targets, const Endpoint &source,
    std::function<bool ()> eligible, std::function<void (int)> apply)
    : QObject(parent)
    , m_targets(targets)
    , m_source(source)
    , m_eligible(std::move(eligible))
    , m_apply(std::move(apply))
{
    m_timer.setTimerType(Qt::PreciseTimer);
    connect(&m_timer, &QTimer::timeout, this, [this]
    {
        if (!m_eligible())
            reset();
        else if (m_active)
            heartbeat();
        else if (!m_round)
            probe();
    });
    QTimer::singleShot(0, this, &TcpPunch::probe);
}

void TcpPunch::check()
{
    if (!m_eligible())
        reset();
}

void TcpPunch::reset()
{
    if (m_round)
        std::exchange(m_round, nullptr)->deleteLater();
    m_timer.start(30000);
    if (std::exchange(m_active, false))
        m_apply(0);
}

void TcpPunch::probe()
{
    if (!m_eligible())
    {
        reset();
        return;
    }
    m_round = new QObject(this);
    const auto guard = [this, round = m_round] { return (m_round == round) && m_eligible(); };
    auto *first = new LoopbackStun(m_round, guard, [this, guard](const LoopbackStun::Result a)
    {
        if (!a || !guard())
        {
            reset();
            return;
        }
        auto *second = new LoopbackStun(m_round, guard, [this, guard, a](const LoopbackStun::Result b)
        {
            const QHostAddress mapped {a->ip};
            if ((a != b) || !guard() || (!m_source.ip.isLoopback() && (!mapped.isGlobal()
                || mapped.isInSubnet(QHostAddress(0x0a000000U), 8) || mapped.isInSubnet(QHostAddress(0xac100000U), 12)
                || mapped.isInSubnet(QHostAddress(0xc0a80000U), 16) || mapped.isInSubnet(QHostAddress(0x64400000U), 10))))
            {
                reset();
                return;
            }
            m_active = true;
            m_timer.start(5000);
            m_apply(a->port);
        });
        second->startBound(m_source.ip, m_source.port, m_targets[1].ip, m_targets[1].port, 3000, true);
    });
    first->startBound(m_source.ip, m_source.port, m_targets[0].ip, m_targets[0].port, 3000, true);
}

void TcpPunch::heartbeat()
{
    const auto &target = m_targets[2];
    auto *socket = new QTcpSocket(m_round);
    socket->setProxy(QNetworkProxy::NoProxy);
    if (!LoopbackStun::bindSource(*socket, m_source.ip, m_source.port, true))
    {
        reset();
        return;
    }
    connect(socket, &QTcpSocket::connected, socket, [this, socket]
    {
        if (!m_eligible())
        {
            reset();
            return;
        }
        const QByteArray request = "HEAD / HTTP/1.1\r\nHost: " + m_targets[2].ip.toString().toLatin1()
            + ':' + QByteArray::number(m_targets[2].port) + "\r\nConnection: close\r\n\r\n";
        if (socket->write(request) != request.size())
            reset();
    });
    // Consume headers as they arrive; a full read buffer can prevent delivery of the remote FIN.
    connect(socket, &QTcpSocket::readyRead, socket, [this, socket, accepted = false]() mutable
    {
        if (accepted)
        {
            socket->readAll();
            return;
        }
        if (!socket->canReadLine() && (socket->bytesAvailable() < 256))
            return;
        const auto status = socket->readLine(256).split(' ');
        if ((status.size() < 2) || !status.front().startsWith("HTTP/1.")
            || (status[1].toInt() < 200) || (status[1].toInt() >= 400))
        {
            reset();
            return;
        }
        accepted = true;
        socket->readAll();
        // A valid reply must be followed by the server closing first, so the tuple can be reused.
        connect(socket, &QTcpSocket::disconnected, socket, &QObject::deleteLater);
    });
    QTimer::singleShot(4000, socket, [this] { reset(); });
    socket->connectToHost(target.ip, target.port);
}
