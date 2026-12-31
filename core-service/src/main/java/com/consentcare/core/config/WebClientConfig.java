package com.consentcare.core.config;

import org.springframework.beans.factory.annotation.Value;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.web.reactive.function.client.WebClient;

@Configuration
public class WebClientConfig {

    @Value("${consentcare.services.risk-service-url}")
    private String riskServiceUrl;

    @Value("${consentcare.services.agent-service-url}")
    private String agentServiceUrl;

    @Value("${consentcare.services.internal-token:}")
    private String internalToken;

    @Bean
    public WebClient riskServiceClient() {
        return buildClient(riskServiceUrl);
    }

    @Bean
    public WebClient agentServiceClient() {
        return buildClient(agentServiceUrl);
    }

    private WebClient buildClient(String baseUrl) {
        WebClient.Builder builder = WebClient.builder().baseUrl(baseUrl);
        if (internalToken != null && !internalToken.isBlank()) {
            builder.defaultHeader("X-Internal-Token", internalToken.trim());
        }
        return builder.build();
    }
}
