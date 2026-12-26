// SPDX-License-Identifier: GPL-2.0-or-later
#include "loopbackstun.h"

#include <utility>

#include <QHostAddress>
#include <QNetworkProxy>
#include <QRandomGenerator>
#include <QtEndian>

#ifdef Q_OS_LINUX
#include <netinet/in.h>
#include <sys/socket.h>
#include <unistd.h>
#endif

using namespace BitTorrent;

LoopbackStun::LoopbackStun(QObject *parent, Guard guard, Callback callback)
    : QObject(parent)
    , m_guard {std::move(guard)}
    , m_callback {std::move(callback)}
{
    m_timeout.setSingleShot(true);
    connect(&m_timeout, &QTimer::timeout, this, [this] { finish({}); });
    connect(&m_socket, &QTcpSocket::connected, this, [this]
    {
        if (!m_guard() || (m_socket.write(m_request) != m_request.size()))
            finish({});
    });
    connect(&m_socket, &QTcpSocket::errorOccurred, this, [this](const QAbstractSocket::SocketError error)
    {
        if (error != QAbstractSocket::RemoteHostClosedError)
            finish({});
    });
    connect(&m_socket, &QTcpSocket::readyRead, this, [this]
    {
        m_response += m_socket.readAll();
        if (!m_guard())
        {
            finish({});
            return;
        }
        const std::string_view data {m_response.constData(), static_cast<std::size_t>(m_response.size())};
        if (!Stun::needsMoreData(data))
            finish(Stun::parseBinding(data, {m_request.constData() + 8, 12}));
    });
    connect(&m_socket, &QTcpSocket::disconnected, this, [this] { finish({}); });
}

LoopbackStun::~LoopbackStun()
{
    m_socket.disconnect(this);
    m_socket.abort();
}

bool LoopbackStun::bindSource(QTcpSocket &socket, const quint16 port)
{
#ifdef Q_OS_LINUX
    // Qt's ReuseAddressHint only sets SO_REUSEADDR on Linux. Both sides need SO_REUSEPORT before bind.
    if (port && (qgetenv("QBT_CHINA_REUSE_TCP_PORT") == QByteArray::number(port)))
    {
        const int fd = ::socket(AF_INET, SOCK_STREAM | SOCK_CLOEXEC | SOCK_NONBLOCK, IPPROTO_TCP);
        if (fd < 0)
            return false;
        const int enable = 1;
        sockaddr_in local {};
        local.sin_family = AF_INET;
        local.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
        local.sin_port = htons(port);
        if ((::setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &enable, sizeof(enable)) != 0)
            || (::setsockopt(fd, SOL_SOCKET, SO_REUSEPORT, &enable, sizeof(enable)) != 0)
            || (::bind(fd, reinterpret_cast<const sockaddr *>(&local), sizeof(local)) != 0)
            || !socket.setSocketDescriptor(fd, QAbstractSocket::BoundState))
        {
            ::close(fd);
            return false;
        }
        return true;
    }
#endif
    return socket.bind(QHostAddress::LocalHost, port, QAbstractSocket::ReuseAddressHint);
}

void LoopbackStun::start(const quint16 sourcePort, const quint16 serverPort, const int timeoutMs, const Target target)
{
    if (!m_callback || !m_request.isEmpty())
        return;

    if (!sourcePort || !serverPort || (sourcePort == serverPort) || (timeoutMs <= 0) || !m_guard())
    {
        finish({});
        return;
    }
    m_request = QByteArray::fromHex("000100002112a442");
    m_request.resize(20);
    for (int i = 8; i < 20; i += 4)
        qToBigEndian(QRandomGenerator::system()->generate(), m_request.data() + i);

    m_socket.setProxy(QNetworkProxy::NoProxy);
    m_socket.setReadBufferSize(65553);
    if (!bindSource(m_socket, sourcePort))
    {
        finish({});
        return;
    }
    m_timeout.start(timeoutMs);
    const QHostAddress destination((target == Target::First) ? 0x7f000002U
        : (target == Target::Second) ? 0x7f000003U : 0x7f000001U);
    m_socket.connectToHost(destination, serverPort);
}

void LoopbackStun::finish(Result result)
{
    auto callback = std::exchange(m_callback, {});
    if (!callback)
        return;
    m_timeout.stop();
    m_socket.abort();
    callback(m_guard() ? result : std::nullopt);
}
