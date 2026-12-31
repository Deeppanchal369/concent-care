package com.consentcare.core.repository;

import com.consentcare.core.model.Role;
import com.consentcare.core.model.User;
import org.springframework.data.domain.Page;
import org.springframework.data.domain.Pageable;
import org.springframework.data.jpa.repository.JpaRepository;
import org.springframework.data.jpa.repository.Query;
import org.springframework.data.repository.query.Param;
import java.util.List;
import java.util.Optional;

public interface UserRepository extends JpaRepository<User, Long> {
    Optional<User> findByUsername(String username);
    Optional<User> findByEmail(String email);
    boolean existsByUsername(String username);
    boolean existsByEmail(String email);
    List<User> findByRole(Role role);
    long countByRole(Role role);
    long countByRoleAndActiveTrue(Role role);
    long countByActiveTrue();
    long countByActiveFalse();

    @Query("SELECT u FROM User u WHERE " +
           "(:query IS NULL OR :query = '' OR " +
           " LOWER(COALESCE(u.fullName, '')) LIKE LOWER(CONCAT('%', :query, '%')) OR " +
           " LOWER(COALESCE(u.username, '')) LIKE LOWER(CONCAT('%', :query, '%')) OR " +
           " LOWER(COALESCE(u.email, '')) LIKE LOWER(CONCAT('%', :query, '%'))) " +
           "AND (:role IS NULL OR u.role = :role) " +
           "AND (:active IS NULL OR u.active = :active)")
    Page<User> searchUsersPaged(@Param("query") String query,
                                @Param("role") Role role,
                                @Param("active") Boolean active,
                                Pageable pageable);
}
