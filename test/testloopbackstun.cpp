// SPDX-License-Identifier: GPL-2.0-or-later
#include <QHostAddress>
#include <QNetworkProxy>
#include <QTcpServer>
#include <QTest>

#include "base/bittorrent/loopbackstun.h"

using namespace BitTorrent;

class TestLoopbackStun final : public QObject
{
    Q_OBJECT

private slots:
    void testProbe_data()
    {
        QTest::addColumn<int>("mode");
        QTest::newRow("valid fragmented reply") << 0;
        QTest::newRow("wrong transaction") << 1;
        QTest::newRow("missing EOF") << 2;
        QTest::newRow("guard withdrawn") << 3;
        QTest::newRow("guard denied") << 4;
        QTest::newRow("source busy") << 5;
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
        bool allowed = (mode != 4);
        int callbacks = 0;
        LoopbackStun::Result result;
        LoopbackStun probe(nullptr, [&] { return allowed; }, [&](const LoopbackStun::Result value)
        {
            ++callbacks;
            result = value;
        });
        probe.start(source, server.serverPort(), (mode == 2) ? 1000 : 4000);
        if (mode < 4)
        {
            QTRY_VERIFY(server.hasPendingConnections());
            QTcpSocket *peer = server.nextPendingConnection();
            QCOMPARE(peer->peerPort(), source);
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
            peer->write(reply.mid(7));
            if (mode != 2)
                peer->disconnectFromHost();
        }
        QTRY_COMPARE(callbacks, 1);
        QCOMPARE(result.has_value(), mode == 0);
        if (result)
        {
            QCOMPARE(result->ip, 0xcb007101U);
            QCOMPARE(result->port, 45650);
        }
        probe.start(source, server.serverPort());
        QTest::qWait(10);
        QCOMPARE(callbacks, 1);
        QVERIFY(!server.hasPendingConnections());
    }
};

QTEST_GUILESS_MAIN(TestLoopbackStun)
#include "testloopbackstun.moc"
