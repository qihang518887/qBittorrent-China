// SPDX-License-Identifier: GPL-2.0-or-later
#include "tcppunch.h"

#include <utility>

#include <QHostInfo>
#include <QNetworkProxy>
#include <QRegularExpression>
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

TcpPunch::Targets TcpPunch::defaults(const unsigned int attempt)
{
    // Static TCP candidates from EasyTier's DEFAULT_TCP_STUN_SERVERS. Rotate only on a new probe.
    static constexpr const char *servers[] = {"stun.hot-chilli.net", "stun.fitauto.ru", "fwa.lifesizecloud.com",
        "global.turn.twilio.com", "turn.cloudflare.com", "stun.voip.blackberry.com", "stun.radiojar.com"};
    const auto first = attempt % std::size(servers);
    const auto second = (first + 1 + ((attempt / std::size(servers)) % (std::size(servers) - 1))) % std::size(servers);
    return {{{{}, 3478, QString::fromLatin1(servers[first]), true}, {{}, 3478, QString::fromLatin1(servers[second]), true},
        {{}, 80, (attempt % 2) ? QStringLiteral("www.qq.com") : QStringLiteral("www.baidu.com"), true}}};
}

TcpPunch::Targets TcpPunch::parse(const QString &text)
{
    if (text == u"auto")
        return defaults(0);
    static const QRegularExpression hostname(QStringLiteral(R"(\A(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}\z)"));
    Targets targets {};
    const QStringList values = text.simplified().split(u' ');
    if (values.size() != 3)
        return {};
    for (int i = 0; i < 3; ++i)
    {
        const auto parts = values.at(i).split(u':');
        if (parts.size() != 2)
            return {};
        const QString host = parts.front().toLower();
        const QHostAddress ip {host};
        const quint16 port = parts.back().toUShort();
        if (!port || (host.size() > 253))
            return {};
        if (ip.isNull())
        {
            if ((host != u"localhost") && !hostname.match(host).hasMatch())
                return {};
        }
        else if (!ip.toIPv4Address() || (ip.toString() != host) || ip.isMulticast() || (ip == QHostAddress::Broadcast))
            return {};
        if (i && ((ip.isLoopback() || (host == u"localhost")) != (targets[0].ip.isLoopback() || (targets[0].host == u"localhost"))))
            return {};
        targets[i] = {ip, port, host};
    }
    if (targets[0].host == targets[1].host)
        return {};
    return targets;
}

TcpPunch::TcpPunch(QObject *parent, const Targets &targets, const Endpoint &source,
    std::function<bool ()> eligible, std::function<void (int)> apply)
    : QObject(parent)
    , m_config(targets)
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
    m_targets = m_config[0].automatic ? defaults(m_attempt++) : m_config;
    resolve(0);
}

void TcpPunch::resolve(const int index)
{
    if (!m_eligible())
    {
        reset();
        return;
    }
    if (index == 3)
    {
        if (m_targets[0].ip == m_targets[1].ip)
            reset();
        else
            startBinding();
        return;
    }
    const auto &target = m_targets[index];
    if (!target.ip.isNull())
    {
        resolve(index + 1);
        return;
    }
    QHostInfo::lookupHost(target.host, m_round, [this, index, round = m_round](const QHostInfo &info)
    {
        if (round != m_round)
            return;
        for (const auto &ip : info.addresses())
        {
            if ((ip.protocol() != QAbstractSocket::IPv4Protocol) || (ip.isLoopback() != m_source.ip.isLoopback())
                || (!ip.isLoopback() && (!ip.isGlobal() || ip.isInSubnet(QHostAddress(0x0a000000U), 8)
                    || ip.isInSubnet(QHostAddress(0xac100000U), 12) || ip.isInSubnet(QHostAddress(0xc0a80000U), 16)
                    || ip.isInSubnet(QHostAddress(0x64400000U), 10))) || ((index == 1) && (ip == m_targets[0].ip)))
                continue;
            m_targets[index].ip = ip;
            resolve(index + 1);
            return;
        }
        reset();
    });
}

void TcpPunch::startBinding()
{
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
        const auto &endpoint = m_targets[2];
        QByteArray host = (endpoint.host.isEmpty() ? endpoint.ip.toString() : endpoint.host).toLatin1();
        if (endpoint.port != 80)
            host += ':' + QByteArray::number(endpoint.port);
        const QByteArray request = "HEAD / HTTP/1.1\r\nHost: " + host + "\r\nConnection: close\r\n\r\n";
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
