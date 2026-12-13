package com.example.kafka.connect.smt;

import org.apache.log4j.AppenderSkeleton;
import org.apache.log4j.Level;
import org.apache.log4j.Logger;
import org.apache.log4j.PatternLayout;
import org.apache.log4j.spi.LoggingEvent;

import java.util.ArrayList;
import java.util.List;

/**
 * 워커와 같은 slf4j → reload4j 경로로 찍힌 로그를 모은다. pilot 워커 패턴으로 렌더링한 줄도 같이 남긴다.
 */
final class LogCapture extends AppenderSkeleton implements AutoCloseable {

  /** k8s-manifests kafka-connect-pilot-values.yaml 의 log4j.appender.stdout.layout.conversionpattern. */
  static final String PILOT_PATTERN = "[%d] %p %X{connector.context}%m (%c)%n";

  final List<LoggingEvent> events = new ArrayList<>();
  final List<String> rendered = new ArrayList<>();
  private final PatternLayout pilot = new PatternLayout(PILOT_PATTERN);
  private final Logger logger = Logger.getLogger(DropLog.LOGGER_NAME);

  LogCapture() {
    logger.setLevel(Level.INFO);
    logger.addAppender(this);
  }

  @Override
  protected synchronized void append(LoggingEvent e) {
    events.add(e);
    rendered.add(pilot.format(e));
  }

  /** 메시지만. */
  List<String> messages() {
    return events.stream().map(LoggingEvent::getRenderedMessage).toList();
  }

  void clear() {
    events.clear();
    rendered.clear();
  }

  @Override
  public void close() {
    logger.removeAppender(this);
  }

  @Override
  public boolean requiresLayout() {
    return false;
  }
}
