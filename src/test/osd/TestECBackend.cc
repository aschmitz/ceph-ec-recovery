// -*- mode:C++; tab-width:8; c-basic-offset:2; indent-tabs-mode:t -*-
// vim: ts=8 sw=2 smarttab
/*
 * Ceph - scalable distributed file system
 *
 * Copyright (C) 2013 Inktank Storage, Inc.
 *
 * This is free software; you can redistribute it and/or
 * modify it under the terms of the GNU Lesser General Public
 * License version 2.1, as published by the Free Software
 * Foundation.  See file COPYING.
 *
 */

#include <iostream>
#include <sstream>
#include <errno.h>
#include <signal.h>
#include "osd/ECBackend.h"
#include "gtest/gtest.h"

using namespace std;

TEST(ECUtil, stripe_info_t)
{
  const uint64_t swidth = 4096;
  const uint64_t ssize = 4;

  ECUtil::stripe_info_t s(ssize, swidth);
  ASSERT_EQ(s.get_stripe_width(), swidth);

  ASSERT_EQ(s.logical_to_next_chunk_offset(0), 0u);
  ASSERT_EQ(s.logical_to_next_chunk_offset(1), s.get_chunk_size());
  ASSERT_EQ(s.logical_to_next_chunk_offset(swidth - 1),
	    s.get_chunk_size());

  ASSERT_EQ(s.logical_to_prev_chunk_offset(0), 0u);
  ASSERT_EQ(s.logical_to_prev_chunk_offset(swidth), s.get_chunk_size());
  ASSERT_EQ(s.logical_to_prev_chunk_offset((swidth * 2) - 1),
	    s.get_chunk_size());

  ASSERT_EQ(s.logical_to_next_stripe_offset(0), 0u);
  ASSERT_EQ(s.logical_to_next_stripe_offset(swidth - 1),
	    s.get_stripe_width());

  ASSERT_EQ(s.logical_to_prev_stripe_offset(swidth), s.get_stripe_width());
  ASSERT_EQ(s.logical_to_prev_stripe_offset(swidth), s.get_stripe_width());
  ASSERT_EQ(s.logical_to_prev_stripe_offset((swidth * 2) - 1),
	    s.get_stripe_width());

  ASSERT_EQ(s.aligned_logical_offset_to_chunk_offset(2*swidth),
	    2*s.get_chunk_size());
  ASSERT_EQ(s.aligned_chunk_offset_to_logical_offset(2*s.get_chunk_size()),
	    2*s.get_stripe_width());

  ASSERT_EQ(s.aligned_offset_len_to_chunk(make_pair(swidth, 10*swidth)),
	    make_pair(s.get_chunk_size(), 10*s.get_chunk_size()));

  ASSERT_EQ(s.offset_len_to_stripe_bounds(make_pair(swidth-10, (uint64_t)20)),
            make_pair((uint64_t)0, 2*swidth));
}

// Test fixture for enhanced validation tests
class ECBackendValidationTest : public ::testing::Test {
protected:
  void SetUp() override {
    // Test setup
  }
};

TEST_F(ECBackendValidationTest, ValidationResult_MatchesData) {
  ECBackend::ValidationResult result1, result2, result3;
  
  // Set up identical data patterns
  result1.data_hash = "test_data_hash_12";
  result1.verify_checksum = 0x12345678;
  result1.primary_checksum = 0xAABBCCDD;
  
  result2.data_hash = "test_data_hash_12";
  result2.verify_checksum = 0x12345678;
  result2.primary_checksum = 0xAABBCCDD;
  
  // Different data pattern
  result3.data_hash = "different_hash__";
  result3.verify_checksum = 0x87654321;
  result3.primary_checksum = 0xDDCCBBAA;
  
  // Test matches_data function
  EXPECT_TRUE(result1.matches_data(result2));
  EXPECT_TRUE(result2.matches_data(result1));
  EXPECT_FALSE(result1.matches_data(result3));
  EXPECT_FALSE(result2.matches_data(result3));
}

TEST_F(ECBackendValidationTest, ValidationResult_DifferentVerifyChecksums) {
  ECBackend::ValidationResult result1, result2;
  
  // Same data hash but different verify checksums (should not match)
  result1.data_hash = "same_data_hash___";
  result1.verify_checksum = 0x11111111;
  
  result2.data_hash = "same_data_hash___";
  result2.verify_checksum = 0x22222222;
  
  EXPECT_FALSE(result1.matches_data(result2));
}

TEST_F(ECBackendValidationTest, ValidationResult_DifferentDataHashes) {
  ECBackend::ValidationResult result1, result2;
  
  // Same verify checksum but different data hashes (should not match)
  result1.data_hash = "data_hash_1_____";
  result1.verify_checksum = 0x12345678;
  
  result2.data_hash = "data_hash_2_____";
  result2.verify_checksum = 0x12345678;
  
  EXPECT_FALSE(result1.matches_data(result2));
}

// Test for checksum collision detection
TEST_F(ECBackendValidationTest, ValidationResult_ChecksumCollisionHandling) {
  ECBackend::ValidationResult result1, result2;
  
  // Same primary checksum but different data (checksum collision case)
  result1.primary_checksum = 0xC011151A;
  result1.data_hash = "original_data___";
  result1.verify_checksum = 0x11111111;
  
  result2.primary_checksum = 0xC011151A;  // Same primary checksum!
  result2.data_hash = "corrupted_data__";  // Different data
  result2.verify_checksum = 0x22222222;    // Different verify checksum
  
  // Should not match due to different verify checksums and data hashes
  EXPECT_FALSE(result1.matches_data(result2));
  
  // This test validates that our dual-checksum approach prevents 
  // accepting corrupted data even when primary checksums collide
}

// Test validation consistency
TEST_F(ECBackendValidationTest, ValidationResult_ConsistencyCheck) {
  std::vector<ECBackend::ValidationResult> results;
  
  // Create consistent results (same data reconstructed from different shard combinations)
  for (int i = 0; i < 5; i++) {
    ECBackend::ValidationResult result;
    result.primary_checksum = 0x600DDA7A;
    result.verify_checksum = 0x98765432;
    result.data_hash = "consistent_data_";
    result.used_shards.insert(i);  // Different shard combinations
    results.push_back(result);
  }
  
  // Verify all results are consistent with each other
  for (size_t i = 0; i < results.size(); i++) {
    for (size_t j = i + 1; j < results.size(); j++) {
      EXPECT_TRUE(results[i].matches_data(results[j]));
    }
  }
  
  // Add an inconsistent result
  ECBackend::ValidationResult bad_result;
  bad_result.primary_checksum = 0xBADDA7A1;
  bad_result.verify_checksum = 0x11111111;
  bad_result.data_hash = "corrupted_data__";
  
  // Verify the bad result doesn't match any good result
  for (const auto& good_result : results) {
    EXPECT_FALSE(good_result.matches_data(bad_result));
  }
}

// Test frequency-based selection logic using actual ECBackend implementation
TEST_F(ECBackendValidationTest, FrequencyBasedSelection) {
  // Simulate different reconstruction results
  std::map<std::string, std::vector<ECBackend::ValidationResult>> data_groups;
  
  // Group 1: 3 identical results (most frequent - should be selected)
  std::string good_hash = "good_data_hash__";
  for (int i = 0; i < 3; i++) {
    ECBackend::ValidationResult result;
    result.data_hash = good_hash;
    result.verify_checksum = 0x600DC4EC;
    result.primary_checksum = 0x600DDA7A;
    data_groups[good_hash].push_back(result);
  }
  
  // Group 2: 1 result (corrupted data - should not be selected)
  std::string bad_hash = "bad_data_hash___";
  ECBackend::ValidationResult bad_result;
  bad_result.data_hash = bad_hash;
  bad_result.verify_checksum = 0xBADC4EC1;
  bad_result.primary_checksum = 0xBADDA7A2;
  data_groups[bad_hash].push_back(bad_result);
  
  // Use the actual ECBackend selection logic
  size_t frequency = 0;
  bool found_expected = false;
  const std::vector<ECBackend::ValidationResult>* best_group = 
    ECBackend::select_best_validation_group(data_groups, 0, frequency, found_expected);
  
  ASSERT_NE(best_group, nullptr);
  EXPECT_EQ(frequency, 3);
  EXPECT_FALSE(found_expected);  // No expected checksum provided
  EXPECT_EQ(best_group->front().data_hash, good_hash);
  EXPECT_EQ(best_group->front().verify_checksum, 0x600DC4EC);
}

// Test expected checksum preference using actual ECBackend implementation
TEST_F(ECBackendValidationTest, ExpectedChecksumPreference) {
  std::map<std::string, std::vector<ECBackend::ValidationResult>> data_groups;
  uint32_t expected_checksum = 0xE4ECED1D;
  
  // Group 1: 3 results but wrong checksum
  std::string frequent_hash = "frequent_data___";
  for (int i = 0; i < 3; i++) {
    ECBackend::ValidationResult result;
    result.data_hash = frequent_hash;
    result.primary_checksum = 0x4806C4EC;  // Wrong checksum
    result.verify_checksum = 0x12345678;
    data_groups[frequent_hash].push_back(result);
  }
  
  // Group 2: 1 result but matches expected checksum
  std::string expected_hash = "expected_data___";
  ECBackend::ValidationResult expected_result;
  expected_result.data_hash = expected_hash;
  expected_result.primary_checksum = expected_checksum;  // Correct checksum!
  expected_result.verify_checksum = 0x87654321;
  data_groups[expected_hash].push_back(expected_result);
  
  // Use the actual ECBackend selection logic
  size_t frequency = 0;
  bool found_expected = false;
  const std::vector<ECBackend::ValidationResult>* best_group = 
    ECBackend::select_best_validation_group(data_groups, expected_checksum, frequency, found_expected);
  
  ASSERT_NE(best_group, nullptr);
  EXPECT_TRUE(found_expected);
  EXPECT_EQ(frequency, 1);  // The expected checksum group has frequency 1
  EXPECT_EQ(best_group->front().primary_checksum, expected_checksum);
  EXPECT_EQ(best_group->front().data_hash, expected_hash);
}

