// SPDX-License-Identifier: GPL-2.0-or-later
#ifdef _WIN32
#include <memory>
#include <string>

#include <libtorrent/session.hpp>
#include <libtorrent/session_params.hpp>
#include <libtorrent/settings_pack.hpp>
#endif

#include <QHostAddress>
#include <QElapsedTimer>
#include <QNetworkProxy>
#include <QTcpServer>
#include <QTest>

#include "base/bittorrent/gatewaymapping.h"
#include "base/bittorrent/loopbackstun.h"
#include "base/bittorrent/tcppunch.h"

using namespace BitTorrent;

class TestLoopbackStun final : public QObject
{
    Q_OBJECT

private slots:
    void testMappingNotifications()
    {
        using Action = TcpPunch::MappingAction;
        const QHostAddress local(0xc0a80105U);
        const auto current = local.toString();
        QCOMPARE(TcpPunch::mappingAction(true, true, local, 1, 18080, 18080, {}, -1), Action::Start);
        QCOMPARE(TcpPunch::mappingAction(false, true, local, 1, 18080, 18080, {}, -1), Action::Ignore);
        QCOMPARE(TcpPunch::mappingAction(true, false, local, 1, 18080, 18080, {}, -1), Action::Ignore);
        QCOMPARE(TcpPunch::mappingAction(true, true, QHostAddress::LocalHostIPv6, 1, 18080, 18080, {}, -1), Action::Ignore);
        QCOMPARE(TcpPunch::mappingAction(true, true, local, 1, 18081, 18080, {}, -1), Action::Ignore);
        QCOMPARE(TcpPunch::mappingAction(true, true, local, 2, 18080, 18080, current, 1), Action::Refresh);
        QCOMPARE(TcpPunch::mappingAction(true, true, local, 1, 0, 18080, current, 2), Action::Ignore);
        QCOMPARE(TcpPunch::mappingAction(true, true, QHostAddress(0xc0a80106U), 2, 0, 18080, current, 2), Action::Ignore);
        QCOMPARE(TcpPunch::mappingAction(true, true, local, 2, 0, 18080, current, 2), Action::Withdraw);
        QCOMPARE(TcpPunch::mappingAction(true, true, local, 2, 18081, 18080, current, 2), Action::Withdraw);
    }

    void testPunchTargets()
    {
        const auto automatic = TcpPunch::parse(QStringLiteral("auto"));
        QVERIFY(automatic[0].automatic);
        QCOMPARE(automatic[0].port, 3478);
        QCOMPARE(automatic[2].host, QStringLiteral("www.baidu.com"));
        QCOMPARE(TcpPunch::defaults(1)[2].host, QStringLiteral("www.qq.com"));
        for (unsigned int i = 0; i < 42; ++i)
        {
            const auto pair = TcpPunch::defaults(i);
            QVERIFY(pair[0].host != pair[1].host);
        }
        QVERIFY(TcpPunch::parse(QStringLiteral("a.example:3478 b.example:3478 example.org:80"))[2].port);
        QVERIFY(!TcpPunch::parse(QStringLiteral("a.example:3478 A.example:80 example.org:80"))[0].port);
        QVERIFY(!TcpPunch::parse(QStringLiteral("a.example:3478 b.example:80 bad/path:80"))[0].port);
        const auto valid = TcpPunch::parse(QStringLiteral("127.0.0.2:3478 127.0.0.3:3478 127.0.0.1:80"));
        QCOMPARE(valid[0].port, 3478);
        QCOMPARE(valid[1].ip, QHostAddress(0x7f000003U));
        QCOMPARE(valid[2].port, 80);
        for (const auto *text : {"", "127.0.0.2:1 127.0.0.2:2 127.0.0.1:80", "127.0.0.2:1 127.0.0.3:2",
                 "127.0.0.2:0 127.0.0.3:2 127.0.0.1:80", "127.0.0.2:1 127.0.0.3:2 192.0.2.1:80"})
            QVERIFY(!TcpPunch::parse(QString::fromLatin1(text))[0].port);
    }

    void testGatewayDescription()
    {
        const QUrl root {QStringLiteral("http://10.100.0.1:5000/igd/root.xml")};
        const QByteArray xml = QByteArrayLiteral("<root><device><serviceList><service>"
            "<controlURL>../upnp/wan</controlURL><serviceType>urn:schemas-upnp-org:service:WANIPConnection:2</serviceType>"
            "</service></serviceList></device></root>");
        const auto found = GatewayMapping::findControl(xml, root);
        QCOMPARE(found.url, QUrl(QStringLiteral("http://10.100.0.1:5000/upnp/wan")));
        QCOMPARE(found.service, QByteArrayLiteral("urn:schemas-upnp-org:service:WANIPConnection:2"));
        QVERIFY(GatewayMapping::findControl(QByteArray(xml).replace("../upnp/wan", "http://10.100.0.2/control"), root).url.isEmpty());
        QVERIFY(GatewayMapping::findControl(QByteArray(xml).replace("WANIPConnection:2", "WANCommonInterfaceConfig:1"), root).url.isEmpty());
        QVERIFY(GatewayMapping::findControl(xml.chopped(1), root).url.isEmpty());
    }

    void testGatewayMapping()
    {
        const QByteArray xml = QByteArrayLiteral("<s:Envelope xmlns:s=\"http://schemas.xmlsoap.org/soap/envelope/\"><s:Body>"
            "<u:GetSpecificPortMappingEntryResponse xmlns:u=\"urn:schemas-upnp-org:service:WANIPConnection:1\">"
            "<NewInternalPort>18080</NewInternalPort><NewInternalClient>10.100.0.2</NewInternalClient>"
            "<NewEnabled>1</NewEnabled></u:GetSpecificPortMappingEntryResponse></s:Body></s:Envelope>");
        const QHostAddress client {QStringLiteral("10.100.0.2")};
        QVERIFY(GatewayMapping::matches(xml, client, 18080));
        QVERIFY(!GatewayMapping::matches(xml, client, 50000));
        QVERIFY(!GatewayMapping::matches(xml, QHostAddress::LocalHost, 18080));
        QVERIFY(!GatewayMapping::matches(QByteArray(xml).replace(">1<", ">0<"), client, 18080));
        QVERIFY(!GatewayMapping::matches(QByteArray(xml).replace("<NewEnabled>", "<NewEnabled>1</NewEnabled><NewEnabled>"), client, 18080));
        QVERIFY(!GatewayMapping::matches(QByteArray(xml).replace("GetSpecificPortMappingEntryResponse", "Fault"), client, 18080));
        QVERIFY(!GatewayMapping::matches(xml.chopped(1), client, 18080));
    }

    void testProbe_data()
    {
        QTest::addColumn<int>("mode");
        QTest::newRow("valid fragmented reply") << 0;
        QTest::newRow("wrong transaction") << 1;
        QTest::newRow("valid reply without EOF") << 2;
        QTest::newRow("truncated reply with EOF") << 7;
        QTest::newRow("incomplete reply timeout") << 8;
        QTest::newRow("guard withdrawn") << 3;
        QTest::newRow("guard denied") << 4;
        QTest::newRow("source busy") << 5;
#ifdef Q_OS_WIN
        QTest::newRow("shared libtorrent IPv4 listener") << 6;
#endif
    }

    void testProbe()
    {
        QFETCH(int, mode);
        QTcpServer server;
        QTcpServer reservation;
        server.setProxy(QNetworkProxy::NoProxy);
        reservation.setProxy(QNetworkProxy::NoProxy);
        QVERIFY(server.listen(QHostAddress::LocalHost));
        QVERIFY(reservation.listen(QHostAddress::LocalHost));
        const quint16 source = reservation.serverPort();
        if (mode != 5)
            reservation.close();
#ifdef Q_OS_WIN
        std::unique_ptr<lt::session> listener;
        if (mode == 6)
        {
            lt::session_params params;
            auto &settings = params.settings;
            settings.set_str(lt::settings_pack::listen_interfaces, "127.0.0.1:" + std::to_string(source));
            settings.set_str(lt::settings_pack::dht_bootstrap_nodes, "");
            settings.set_bool(lt::settings_pack::enable_dht, false);
            settings.set_bool(lt::settings_pack::enable_lsd, false);
            settings.set_bool(lt::settings_pack::enable_upnp, false);
            settings.set_bool(lt::settings_pack::enable_natpmp, false);
            settings.set_bool(lt::settings_pack::listen_system_port_fallback, false);
            settings.set_int(lt::settings_pack::max_retry_port_bind, 0);
            listener = std::make_unique<lt::session>(params);
            QTRY_COMPARE(listener->listen_port(), source);
        }
#endif
        bool allowed = (mode != 4);
        int callbacks = 0;
        LoopbackStun::Result result;
        LoopbackStun probe(nullptr, [&] { return allowed; }, [&](const LoopbackStun::Result value)
        {
            ++callbacks;
            result = value;
        });
        probe.start(source, server.serverPort(), (mode == 8) ? 1000 : 4000);
        if ((mode != 4) && (mode != 5))
        {
            QTRY_VERIFY(server.hasPendingConnections());
            QTcpSocket *peer = server.nextPendingConnection();
            QCOMPARE(peer->peerPort(), source);
            if (mode == 6)
            {
                QTcpSocket incoming;
                incoming.setProxy(QNetworkProxy::NoProxy);
                incoming.connectToHost(QHostAddress::LocalHost, source);
                QVERIFY(incoming.waitForConnected(2000));
            }
            QTRY_COMPARE(peer->bytesAvailable(), 20);
            const QByteArray request = peer->readAll();
            QCOMPARE(request.left(8), QByteArray::fromHex("000100002112a442"));
            QByteArray reply = QByteArray::fromHex("0101000c2112a442") + request.mid(8) + QByteArray::fromHex("0020000800019340ea12d543");
            if (mode == 1)
                reply[8] ^= 1;
            peer->write(reply.left(7));
            QTest::qWait(10);
            QCOMPARE(callbacks, 0);
            if (mode == 3)
                allowed = false;
            if ((mode == 7) || (mode == 8))
                reply.chop(1);
            peer->write(reply.mid(7));
            if ((mode != 2) && (mode != 8))
                peer->disconnectFromHost();
        }
        QTRY_COMPARE(callbacks, 1);
        QCOMPARE(result.has_value(), (mode == 0) || (mode == 2) || (mode == 6));
        if (result)
        {
            QCOMPARE(result->ip, 0xcb007101U);
            QCOMPARE(result->port, 45650);
            if ((mode == 2) || (mode == 6))
            {
                QTcpServer sink;
                sink.setProxy(QNetworkProxy::NoProxy);
                QVERIFY(sink.listen(QHostAddress::LocalHost));
                QTcpSocket next;
                next.setProxy(QNetworkProxy::NoProxy);
                QVERIFY(next.bind(QHostAddress::LocalHost, source, QAbstractSocket::ReuseAddressHint));
                next.connectToHost(QHostAddress::LocalHost, sink.serverPort());
                QTRY_VERIFY(sink.hasPendingConnections());
                QCOMPARE(sink.nextPendingConnection()->peerPort(), source);
            }
        }
        probe.start(source, server.serverPort());
        QTest::qWait(10);
        QCOMPARE(callbacks, 1);
        QVERIFY(!server.hasPendingConnections());
        if (mode == 6)
        {
            // Keep the real patched Windows libtorrent listener alive throughout both probes and renewals.
            QTcpServer second;
            QTcpServer sink;
            second.setProxy(QNetworkProxy::NoProxy);
            sink.setProxy(QNetworkProxy::NoProxy);
            QVERIFY2(second.listen(QHostAddress(0x7f000002U)), qPrintable(second.errorString()));
            QVERIFY(sink.listen(QHostAddress::LocalHost));
            QTcpServer first;
            first.setProxy(QNetworkProxy::NoProxy);
            QVERIFY(first.listen(QHostAddress::LocalHost));
            const TcpPunch::Targets targets {{{first.serverAddress(), first.serverPort()},
                {second.serverAddress(), second.serverPort()}, {{}, sink.serverPort(), QStringLiteral("localhost")}}};
            int announced = 0;
            TcpPunch punch(nullptr, targets, {QHostAddress::LocalHost, source}, [&] { return allowed; },
                [&](int port) { announced = port; });
            for (auto *target : {&first, &second})
            {
                qInfo() << "Awaiting STUN" << target->serverAddress() << target->serverPort() << "source" << source;
                QTRY_VERIFY(target->hasPendingConnections());
                auto *peer = target->nextPendingConnection();
                QCOMPARE(peer->peerPort(), source);
                QTRY_COMPARE(peer->bytesAvailable(), 20);
                QCOMPARE(announced, 0);
                peer->write(QByteArray::fromHex("0101000c2112a442") + peer->readAll().mid(8)
                    + QByteArray::fromHex("0020000800019340ea12d543"));
                peer->disconnectFromHost();
            }
            QTRY_COMPARE(announced, 45650);
            QElapsedTimer elapsed;
            elapsed.start();
            for (int tick = 1; tick <= 2; ++tick)
            {
                qInfo() << "Awaiting heartbeat" << tick << "port" << announced;
                QTRY_VERIFY_WITH_TIMEOUT(sink.hasPendingConnections(), 7000);
                QVERIFY(qAbs(elapsed.elapsed() - tick * 5000) < 1500);
                auto *peer = sink.nextPendingConnection();
                QCOMPARE(peer->peerPort(), source);
                QTRY_VERIFY(peer->canReadLine());
                QCOMPARE(peer->readLine(), QByteArrayLiteral("HEAD / HTTP/1.1\r\n"));
                QTRY_VERIFY(peer->canReadLine());
                QCOMPARE(peer->readLine(), QByteArray("Host: localhost:") + QByteArray::number(sink.serverPort()) + "\r\n");
                peer->readAll();
                peer->write("HTTP/1.1 204 No Content\r\nConnection: close\r\nX-Test: " + QByteArray(2048, 'a') + "\r\n\r\n");
                peer->disconnectFromHost();
            }
            QCOMPARE(announced, 45650);
            allowed = false;
            punch.check();
            QCOMPARE(announced, 0);
            QVERIFY(!first.hasPendingConnections() && !second.hasPendingConnections());
        }
    }
};

QTEST_GUILESS_MAIN(TestLoopbackStun)
#include "testloopbackstun.moc"
